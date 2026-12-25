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
    tools_check,
    tools_convert,
    tools_dfm,
    tools_doc,
    tools_drawing,
    tools_features,
    tools_guide,
    tools_inspect,
    tools_motion,
    tools_recognize,
    tools_release,
    tools_select,
    tools_sheetmetal,
    tools_sketch,
    tools_surface,
    tools_tube,
    tools_weldment,
)
from .registry import TOOLS, app, configure  # noqa: F401

INSTRUCTIONS = """\
SolidWorks CAD server. Every length is in millimetres and every angle in degrees, in and out.
For a design request ("build an interceptor drone frame", "design a bracket for ...") call design_guide first: topic 'workflow',
then the matching one (multirotor, fixed_wing, structures, sheet_metal, fasteners, materials, release). Topic 'tools' says which tool
does what, with the details left out here. Choose missing numbers yourself, state them as assumptions, and build part by part.

1. Start: sw_info, new_document, open_document, import_file (STEP, IGES, Parasolid, STL; repair=true mends missing faces).
   recognize_features reads the holes, pockets and bosses of an imported part, convert_to_features makes the whole part, or
   single ones of them, features with dimensions.
2. Sketch: start_sketch(on='plane:Top' | 'face@x,y,z' | '3d') tells how the sketch axes lie in the model, sketch(entities=[...])
   draws (polyline with radius for rounded outlines, mirror for symmetry, bolt circles, airfoils, text, DXF outlines),
   finish_sketch(fully_define=true) closes it. edit_sketch, list_sketch and modify_sketch change one; list_sketch(check=true)
   says why an outline does not extrude.
3. Features use the latest sketch unless one is named: extrude, revolve, sweep, loft, hole (Hole Wizard), fillet, chamfer, shell,
   draft, rib, wrap, helix, patterns, mirror, ref_plane, tube_route. Bodies: combine, split_body, move_body, indent, surface,
   thicken, mould_split, delete_faces, move_faces. Sheet metal: sheet_metal_base, edge_flange, miter_flange, hem, cross_break,
   sheet_metal_gusset, flat_pattern. Weldments: structural_member, trim_members, end_cap, gusset, weld_bead, cut_list.
   edit_feature and set_dimensions change what is there. Read note, warning and broken_later in every result.
4. References: 'face@x,y,z' and 'edge@x,y,z' (a point on it), or indices from list_faces and list_edges, which change after
   every feature; 'plane:Front|Top|Right' or any plane name; 'body:Name'; in an assembly 'face:Part-1/7', 'plane:Part-1/Top'.
   selection() reads what the user has selected in SolidWorks ('this hole'); call it before other tools.
5. Check: screenshot, list_features (rebuild errors), check_geometry, mass_properties, bounding_box, measure, draft_check,
   dfm_check, tolerance_stack. Strength by hand formulas: member_check, frame_check, joint_check, plate_check. ok: null means that
   something was not checked: read not_checked and tell the user.
6. Assemblies: insert_component, add_mate, list_mates, edit_component, interference_check (minimum_clearance for gaps), bom,
   motion_range (positions over a travel), motion_study (motors, gravity, contact, springs), exploded_view, subassembly.
7. Data: set_material, custom_properties (part number, revision, export-control marking), configurations, configuration_table
   (dash numbers, also from .xlsx or .csv), equations, add_datum, add_geometric_tolerance, dimxpert.
8. Output: save_document (replaces an existing SolidWorks file only with overwrite=true), export, create_drawing and the view,
   dimension and table tools, drawing_check before a drawing goes out, release (dry_run=true first) for issued revisions.

A call that fails leaves nothing behind unless it says so; feature_action(action='delete'), and undo in a part, take back what
succeeded, but not a whole import made into features (convert_to_features) or a repair of a solid one: save before those.
A memory_warning means that Windows is nearly out of memory: save at once and tell the user.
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
