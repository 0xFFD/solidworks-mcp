"""The MCP server: instructions for the model, and every tool from the tools_* modules."""

from __future__ import annotations

import contextlib
import difflib
import inspect
from functools import partial
from typing import Any

import anyio.to_thread
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import ValidationError

from . import (  # noqa: F401
    __version__,
    tools_analysis,
    tools_assembly,
    tools_dfm,
    tools_doc,
    tools_drawing,
    tools_features,
    tools_guide,
    tools_inspect,
    tools_release,
    tools_sheetmetal,
    tools_sketch,
    tools_surface,
    tools_tube,
    tools_weldment,
)
from .registry import TOOLS, app, configure  # noqa: F401

INSTRUCTIONS = """\
SolidWorks CAD server. Units: every length is in millimetres and every angle in degrees, in and out.
For any design request ("build an interceptor drone frame", "design a bracket for ..."), call
design_guide first (topic 'workflow', then the matching one such as 'multirotor' or 'fixed_wing'): it gives
the modelling approach, sizing rules, standard mounting patterns and a step-by-step recipe. Choose the
missing numbers yourself, state them as assumptions, and build part by part.
Typical part workflow:
1. sw_info -> SolidWorks version and open documents. new_document(kind="part"), open_document(path), or
   import_file(path) for STEP/IGES/Parasolid models of bought-in parts.
2. start_sketch(on="plane:Top" | "plane:Front" | "plane:Right" | "face:N" | "face@x,y,z") -> returns how
   sketch X/Y map to model space. sketch(entities=[...]) adds lines, circles, arcs, rectangles, slots,
   polygons, splines, bolt circles, hole grids, NACA airfoils and engraved text in sketch coordinates
   (or model coordinates with coords="model"); polyline with radius draws any rounded outline and
   mirror:'both' makes symmetric copies (2D sketches, not text). A call that fails draws nothing. edit_sketch reopens an existing sketch; list_sketch and
   modify_sketch trim, offset, convert edges, add relations and driving dimensions, move or delete items.
   start_sketch(on="3d") opens a 3D sketch for sweep paths; its relations (along_x/y/z) and dimensions (true length) fully define routes.
   finish_sketch(fully_define=true) closes it and reports whether it is fully defined; after an edit it also returns the new
   volume and rebuild_errors, the features that fail now.
3. Features use the latest sketch unless one is named: extrude (boss or cut; up_to a face, plane or body with an offset,
   thin= for walls from open profiles), revolve, sweep, loft, then
   fillet, chamfer, shell, hole (Hole Wizard: plain, counterbore, countersink, tapped, at exact
   positions), draft, linear_pattern, circular_pattern (skip= leaves instances out), driven_pattern (table/sketch/curve), mirror, ref_plane (also square
   to a path for sweep profiles, tangent to a cylinder, through three points), ref_axis, cosmetic_thread,
   helix (springs, modelled threads), wrap (text and outlines round a shaft or cone). Multibody: list_bodies, combine, move_body, split_body, delete_body,
   surface (surface bodies as split tools), knit_surfaces (into a solid when closed), thicken (skins), fill_surface, trim_surface, mould_split (core/cavity
   blocks for layup tools and moulds, flat or along a parting surface), delete_faces and move_faces (direct
   editing, e.g. defeaturing imported STEP parts), 'body:Name' references.
   edit_feature changes an existing feature's end, depth, radius, thickness, pattern count or gaps, hole size and thread depth, helix pitch, body move
   or wrap depth, and re-bases reference planes and axes; broken_later in its result names later features the change broke.
   Sheet metal: sheet_metal_base (closed outline or open profile), edge_flange, miter_flange, jog (joggles), hem, forming_tool (dimples, flanged holes, louvres, ribs), create_forming_tool (custom punches), sketched_bend, closed_corner, convert_to_sheet_metal, flat_pattern (blank size,
   flatten, DXF export); design_guide('sheet_metal') has bend radii and a tray recipe.
4. Pick faces and edges with list_faces / list_edges (indices change after every feature) or by point:
   "face@x,y,z", "edge@x,y,z". Planes: "plane:Front|Top|Right" or any plane name.
5. Check the result: screenshot (returns an image), list_features (rebuild errors, broken mates), mass_properties,
   bounding_box, check_geometry, measure (distance_mm is the clearance), tolerance_stack (worst case and RSS clearances; angles or sensitivities for 2D/3D, formulas, GD&T zones). Fix with set_dimensions,
   feature_action, undo.
6. Engineering data: set_material / list_materials, custom_properties (part number, revision,
   export-control marking), release (revision, issue files, checksummed release log; no PDM needed; dry_run=true first lists everything in the way,
   components='check' or 'pack' for assemblies; one that fails is taken back, so fix the cause and call it again), release_status (what is released,
   and whether files changed since), equations (values in the document's units, see value_units; write units in expressions: 10mm), configurations (variants: set_dimensions and feature_action take
   configurations=[...]; configuration_table builds a dash-number family from rows; feature_action(unsuppress) brings back only the named features), document_settings (units, ASME or ISO drafting standard),
   add_datum, add_datum_target, add_geometric_tolerance (composite frames, projected zones; put the datums it refers to on the model first with add_datum) and
   add_surface_finish (GD&T on part or assembly component faces, carried into drawings); annotation_views groups them by viewing direction; dimxpert applies a
   complete automatic MBD scheme from chosen datum faces.
7. Output: save_document (native files; another existing file is only replaced with overwrite=true), export (STEP AP242/AP214/AP203,
   IGES, Parasolid, STL and 3MF with mesh={'deviation': 0.02}, PDF,
   DXF, DWG, PNG), create_drawing (standard views, model dimensions and GD&T; sheet_format='iso' or 'ansi' adds the border and title block; ISO formats for A4 are portrait: sheet='A4V'), section_view (exclude=[shafts, bolts] leaves components uncut in an assembly), add_note;
   detail_view, projected_view, auxiliary_view, broken_view, breakout_section, add_view (incl. flat_pattern and exploded), edit_view (move, rescale,
   configuration, display, centre marks, delete), sheets, drawing_dimension (also hole_callout and ordinate), view_dimensions (arrange, text such as 4X, tolerances),
   drawing_table (bom with balloons: parts, top_level or indented; revision block, rows are added to the one there; hole table, weldment cut list; placed in free space unless given a position).
   Views take the next free letter unless label is given; a cut that meets no material is refused and leaves nothing behind.
Weldments: structural_member (tube, bar, angle, channel along sketch lines; frames, rigs, GSE), trim_members (corner trim/extend), end_cap, gusset, cut_list,
member_check (hand-calc bending, deflection, buckling and margins of safety of a member; no Simulation needed).
Assemblies: insert_component (origin at position), add_mate (incl. limit_distance/limit_angle travel stops, width,
symmetric, gear, slot, hinge, rack_pinion, screw, universal_joint, cam; a mate that over-defines the assembly is refused and taken out again), exploded_view (incl. radial steps), subassembly (form,
dissolve, save_out), motion_study (motors up to 120 rpm, positions and whole turns over time), list_components (position, constrained: fully/under/over),
interference_check (also inside sub-assemblies), bom (mass budget; one line per configuration, top_level_only=false lists the parts of every level).
A memory_warning in a result means Windows is nearly out of memory: save at once and tell the user.
Results are proposals for an engineer to review; check every model and drawing before release.
"""


def _nearest(name: str, known: list[str]) -> str | None:
    """The parameter a wrong name most likely means: a similar spelling, else one that shares a word ('save_changes': save)."""
    if close := difflib.get_close_matches(name, known, 1):
        return close[0]
    return next((k for k in known if set(k.split("_")) & set(name.split("_"))), None)


def _unknown_arguments(name: str, arguments: dict[str, Any]) -> str | None:
    """What is wrong when a call names parameters the tool does not have. They would be dropped without a word, and the tool
    would do something else than it was asked, with its defaults."""
    fn = next((fn for fn, _ in TOOLS if fn.__name__ == name), None)
    known = list(inspect.signature(fn).parameters) if fn is not None else []
    unknown = [a for a in arguments or {} if a not in known]
    if fn is None or not unknown:
        return None
    hints = [f"{u} (did you mean {near}?)" if (near := _nearest(u, known)) else u for u in unknown]
    return f"{name} has no parameter {', '.join(hints)}, so nothing was done. Its parameters: {', '.join(known) or 'none'}."


class Server(MCPServer):
    """Also refuses unknown parameters, and writes the calls that never reach a tool to the audit log: an unknown tool, or
    arguments that do not fit."""

    async def call_tool(self, name: str, arguments: dict[str, Any], context: Any = None) -> Any:
        wrong = _unknown_arguments(name, arguments)
        if wrong:
            with contextlib.suppress(OSError):
                await anyio.to_thread.run_sync(partial(app().audit.record, name, arguments, False, error=wrong))
            raise ToolError(wrong)
        try:
            return await super().call_tool(name, arguments, context)
        except ToolError as e:
            if isinstance(e.__cause__, ValidationError) or name not in {fn.__name__ for fn, _ in TOOLS}:
                with contextlib.suppress(OSError):
                    await anyio.to_thread.run_sync(partial(app().audit.record, name, arguments, False, error=str(e)))
            raise


mcp = Server(
    name="solidworks",
    title="SolidWorks",
    version=__version__,
    instructions=INSTRUCTIONS,
    website_url="https://github.com/0xFFD/solidworks-mcp",
)

for _fn, _annotations in TOOLS:
    mcp.add_tool(_fn, annotations=_annotations, structured_output=False)


@mcp.prompt(name="design", title="Design hardware in SolidWorks", description="Design a part or assembly from a short request, e.g. 'an interceptor drone frame'.")
def design_prompt(request: str) -> str:
    steps = [
        f"Design the following in SolidWorks using the solidworks tools: {request}",
        "",
        "1. Call design_guide('workflow') and the guide that matches the request (multirotor, fixed_wing, ...).",
        "2. Decide the missing requirements yourself (size, materials, components it must carry) and list them as assumptions.",
        "3. Plan the parts and how they join, then model each part, checking every feature result and taking screenshots.",
        "4. Set materials and custom properties, run check_geometry and mass_properties, assemble with mates and run interference_check.",
        "5. Save every file, export STEP, create drawings for manufactured parts, and report mass, centre of mass, files and open engineering checks.",
    ]
    return chr(10).join(steps)
