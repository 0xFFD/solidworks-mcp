# solidworks-mcp

**An MCP server that lets AI agents design in [SolidWorks](https://www.solidworks.com).** It sketches, builds features, places standard holes exactly, adds GD&T, makes drawings, exports STEP and checks its own work with mass properties, geometry checks and screenshots. It works from Claude Code, Codex CLI, Cursor, VS Code, Windsurf, Gemini CLI, Claude Desktop and opencode.

It was built for aerospace and defence parts, so every call is written to a tamper-evident audit log, file access is confined to folders you choose, and exports can be blocked until a part carries an export-control marking.

The bracket below was modelled, toleranced and drawn entirely through the server's tools, from a blank part to the PDF drawing:

| Part (`screenshot`) | Drawing (`create_drawing`, `section_view`, `add_note`) |
|---|---|
| ![bracket](https://raw.githubusercontent.com/0xFFD/solidworks-mcp/main/docs/images/bracket-isometric.png) | ![drawing](https://raw.githubusercontent.com/0xFFD/solidworks-mcp/main/docs/images/bracket-drawing.png) |

The plate is 7075-T6 aluminium with counterbored M6 holes and M5 tapped holes placed at exact coordinates. Datum A carries a flatness tolerance, the counterbores a position tolerance of Ø0.1 at MMC to A and B at MMC, and the drawing picks all of that up together with the hole callouts and a section view. The calls were `new_document → start_sketch → sketch → finish_sketch(fully_define) → extrude → fillet → hole (counterbore) → hole (tapped) → extrude (cut) → chamfer → set_material → custom_properties → add_datum → add_geometric_tolerance → add_surface_finish → check_geometry → mass_properties → export (STEP) → create_drawing → section_view → add_note → export (PDF)`.

## From one sentence to an airframe

Agents are good at following a request and bad at knowing that a 5 inch quad needs motors at least 137 mm apart, that a 30.5 mm flight controller stack is a 43.13 mm bolt circle, or that bolts in carbon plate want three diameters of edge distance. `design_guide` gives them that knowledge together with a verified step-by-step recipe, and the sketch tool has the vocabulary airframes need: rounded outlines, bolt circles, NACA airfoils, engraved part numbers and mirrored copies.

We tested this with independent agents that had nothing but this server and one sentence:

- **"Build an interceptor drone frame."** A fresh Claude Code session read the guide and chose a stretched-X layout for 5 inch props. It built the bottom plate, top plate, standoffs and nose fairing as separate parts, mated them into an assembly, checked interference, exported STEP and reported a 139 g frame with its centre of mass on the centreline. That took 117 tool calls in 7 minutes. Its single error was a material name, which it corrected from the suggestion in the error message. It also ran its own arm stiffness check, and it spotted that the prop discs overlapped the corners of the centre plate in plan view. That was a real flaw in the recipe, and the recipe has since been corrected.
- **"Design the main wing for a small fixed-wing interceptor UAV."** The guide has no recipe for this, so the agent designed the wing from the fixed-wing rules on its own. It made a 1000 mm span wing with 25 degree leading-edge sweep, tapering from a NACA 2410 root to a NACA 2409 tip with 2 degrees of washout, and lofted it between airfoil sections. It cut a bore for a carbon spar tube along the quarter-chord line, mirrored the half-wing and checked the geometry. It then exported the wing and reported wing loading, stall speed and where the centre of mass should go. That took 35 tool calls in under 3 minutes, with no errors.
- **The same frame request with a small model.** Claude Haiku built the same five-file interceptor assembly in 109 tool calls and under 6 minutes, for about 6 cents of model usage. The result was 141 g with no interferences, and it used the BOM tool for the weight budget. Its three errors were all corrected from the server's messages, and material names like "6061-T6" are now matched to "6061-T6 (SS)" automatically. The server does not depend on the strongest model to fill gaps.
- **Codex CLI with an OpenAI model.** Codex declined the word "interceptor" on its own policy grounds and offered only a non-functional mock-up, which is a decision made by the model, not by this server. Given "Build a 5-inch quadcopter frame in SolidWorks." instead, it read the guide, followed the multirotor recipe and built a one-piece 250 mm CFRP X-frame with motor patterns and a 30.5 mm stack in 30 tool calls. It passed the geometry check and was saved as a part. Its one error was calling `set_material` with `material=` instead of `name=`, and both are now accepted.

| Interceptor frame from the recipe (141 g, centre of mass on the centreline) | Bottom plate: arms, motor patterns, 30.5 mm stack, lightening slots, engraved part number |
|---|---|
| ![interceptor frame](https://raw.githubusercontent.com/0xFFD/solidworks-mcp/main/docs/images/interceptor-assembly.png) | ![bottom plate](https://raw.githubusercontent.com/0xFFD/solidworks-mcp/main/docs/images/interceptor-bottom-plate.png) |

The wing the agent designed from one sentence:

![wing designed by an agent](https://raw.githubusercontent.com/0xFFD/solidworks-mcp/main/docs/images/agent-wing.png)

The plates are 5 mm and 2 mm quasi-isotropic CFRP, the standoffs are 6061-T6 hex with tapped M3 ends, and the fairing is a lofted and shelled PA12 part. Each part has its material, part number and description set, and the assembly is exported to STEP. In clients that show MCP prompts, the `design` prompt starts the same workflow.

The results are first designs to hand to an engineer, not parts ready to fly. The agents say so themselves, and each one lists what still needs checking (vibration, crash loads, mounting details).

## Why another SolidWorks MCP?

The existing servers cover a few sketch and extrude calls, are written against older SolidWorks versions, and most have never been run against a live session. This one was written against the SolidWorks 2026 API, and every tool has been exercised through the MCP protocol on a real installation.

| | solidworks-mcp |
|---|---|
| Modelling | 2D and 3D sketches with exact coordinates in sketch or model space, outlines from DXF files, airfoils and curves from equations, sketch editing (trim, offset, mirror, convert edges, relations, driving dimensions, move, rotate, copy, delete), extrude (up to faces, planes and bodies, from an offset, thin walls from open profiles), revolve (solid or thin), sweep (including round sections along a path), helices and spirals for springs and modelled threads, loft, fillets (constant, asymmetric, conic, variable radius, face and full round), chamfer, shell, draft, ribs, domes, linear, circular, table-driven, sketch-driven and curve-driven patterns of features or bodies, mirror, multibody combine, split, delete and move/copy, a body pressed into another with a clearance and a wall, surface bodies (extruded, revolved, lofted, boundary, swept, ruled, planar, offset) knitted into solids, thickened into skins or used as split tools, mould halves along a parting line found on the part, whole imported parts turned into features with dimensions, or their holes, fillets and pockets one by one, missing and faulty faces of imports mended, bent tubes and harness runs with their bend table, text and outlines wrapped round curved faces, reference planes, axes and coordinate systems |
| Weldments | Structural members (rectangular, square and round tube, round and flat bar, angle, channel) along 2D or 3D sketch lines, with mitred or butted corners and gaps for the weld, tubes coped to round members and braces cut to a slant with a template for the saw or grinder, profiles turned, mirrored and lined up with a direction, end caps on open tube ends, triangular and polygonal gussets, fillet weld beads between bodies or along edges (one side, both sides, all around, part of the joint, intermittent, staggered) with the total length and mass for each size, and a cut list (quantities, cut lengths in mm whatever the document's units, end angles, plate sizes, material, masses, a saw plan for bars of a given length, CSV); profiles are generated from their dimensions and kept in `profiles/generated` in the workspace |
| Sheet metal | Base flanges from closed outlines or open L, U, Z and hat profiles, a K-factor, bend deduction or bend allowance for each sheet, edge flanges at any angle along a whole edge or part of it (tabs) with their own bend radius, relief and bend value (also looked up in a gauge table), flanges along rounded plate ends, miter flanges along chains of edges (with return lips or a profile of straight lines), transitions between two open profiles that flatten (cones, round to square), forming tools from the design library or custom punches (dimples, embosses, flanged holes, louvres, lances, ribs) placed exactly, hems (closed, open, teardrop, rolled, double), sketched bends with a chosen fixed side, closed corners, rounded or chamfered corners, round, square and slotted corner reliefs, gussets pressed into bends, cross breaks, cuts across bends made in the unfolded sheet, cuts square to an inclined wall, conversion of solids (such as imported brackets) to sheet metal, flat pattern size (the smallest rectangle around the blank), bend count and a bend schedule for the press brake for each sheet metal body, flatten and fold, flat-pattern DXF/DWG export with bend lines and forming tool outlines, one file for each body (blocked without an export-control marking when required) |
| Holes | Hole Wizard plain, counterbore, countersink (including 100 degree aerospace countersinks) and tapped holes from ISO, ANSI metric and ANSI inch tables, with every centre placed exactly where you ask |
| GD&T and MBD | Datums, datum targets (points, circular and rectangular areas), feature control frames (all 14 characteristics, diameter zones, MMC and LMC on tolerances and datums, composite position and profile frames, projected tolerance zones, all-around, all-over and between modifiers, unequally disposed profiles), surface finish symbols and cosmetic threads on parts or assembly components, automatic DimXpert schemes (datums, sizes, flatness, perpendicularity, position and runout for prismatic and turned parts), single DimXpert datums, dimensions and frames on the faces you name, general tolerances of ISO 2768-1, carried into drawings and STEP. Tolerances are given in mm and written in the model's own unit: on an inch part 0.254 mm reads .01 in the frame |
| Drawings | Standard three views plus isometric in first or third angle projection, model dimensions, hole callouts and GD&T imported, full, half, offset and aligned section, break-out section, detail, projected, auxiliary and broken views, any model view, exploded assembly or sheet metal flat pattern view on further sheets, drawings of any configuration, shafts and fasteners left uncut in sections, centre marks and centrelines, reference and ordinate dimensions between model edges, hole callouts for plain cuts, text around dimensions (4X, TYP), listing, moving and tolerancing (±, bilateral, limit, basic, ISO fits such as H7/g6) the dimensions of a view and the sizes in a hole callout with their precision, cropped views, alternate positions, weld symbols (ISO 2553 and AWS), bills of materials with balloons, revision blocks that take further rows, with revision symbols, hole, bend and weld tables, notes with leaders and flags, a check of the finished sheet, PDF and DWG export. Drawings take the part's units and drafting standard |
| Engineering data | Materials from the SolidWorks databases (with density, yield and modulus) plus a bundled database of generic CFRP, aramid, G10/FR4 and engineering polymer grades, custom properties for part number, revision and markings, equations and global variables, configurations (part variants with their own dimensions and suppressed features), ASME or ISO drafting standard |
| Design knowledge | `design_guide` with workflows, multirotor and fixed-wing sizing, standard mounting patterns, ISO 273 clearances, tap drills, edge distances, machining, sheet metal (bend radii by alloy, K-factors, hole-to-bend distances, an avionics tray recipe), composite and additive rules, quick stiffness checks and release checks |
| Checks | Mass, centre of mass and inertia tensor of a model or of some of its components or bodies, about any point or in a coordinate system, exact bounding box, body fault check with the place of each fault, openings and gaps of an import, rebuild errors and broken mates, measurement, interference and clearance (also inside sub-assemblies), draft and undercuts, what a tank holds, manufacturing rules for sheet metal, machined, printed and moulded parts, holes and pockets read from imported solids, and screenshots returned as images |
| Strength by hand formulas | Members (bending, twist, column, sideways and wall buckling), whole weldment frames (reactions, deflection, margins, buckling, natural frequencies), bolt patterns, preloaded bolts, fillet welds, lugs and flat panels, each with its sources and with what it does not cover |
| Picking geometry | `list_faces` and `list_edges` describe every face and edge (type, outward normal, radius, axis, hole or boss, a point on it), and any entity can be picked by index or by a point near it: `face@50,0,0` |
| Exports | STEP AP242 (with the MBD licence), AP214 and AP203, IGES, Parasolid, STL, 3MF, PDF, DXF, DWG, eDrawings, PNG. Every STEP file is read back to confirm the protocol and that it holds solid geometry. STL and 3MF take a tolerance, can keep the model's origin, and are read back for triangles and size. An exploded assembly goes into model files as assembled, and sheet metal that goes out flat is flagged |
| Assemblies | Insert components (by configuration, turned, several at once), move, replace and hide them, mates by faces, edges or the planes, axes and origins of the parts (coincident, concentric, distance, angle, parallel, perpendicular, tangent, lock, and limit distance and angle for travel stops, width, symmetric, gear, slot, hinge, rack and pinion, screw, universal joint, cam follower and path), exploded views with exact translation, rotation and radial steps, positions and clearances of a mechanism over its travel, motion studies with motors, gravity, contact and springs, listing of components and mates with their errors, interference and clearance check |
| Every client | `solidworks-mcp install` configures Claude Code, Claude Desktop, Codex CLI, Cursor, VS Code, Windsurf, Gemini CLI and opencode |

## Install

Requirements: Windows 10 or 11, a licensed SolidWorks installation and Python 3.10 or newer. The server talks to SolidWorks through its COM API, so it runs on the same machine as SolidWorks.

```powershell
uv tool install git+https://github.com/0xFFD/solidworks-mcp    # or: pipx install git+https://github.com/0xFFD/solidworks-mcp
solidworks-mcp doctor        # checks pywin32, the SolidWorks registration, templates and the workspace
solidworks-mcp install       # registers the server with every MCP client it finds
```

`install` writes the configuration of every detected client and keeps a one-time `.bak-solidworks-mcp` backup of each file it changes. Pick clients with `--client codex,cursor`, preview with `--dry-run`, and undo with `solidworks-mcp uninstall`. Options such as `--workspace`, `--read-only` or `--require-marking` given to `install` are written into the client configurations.

SolidWorks starts automatically on the first call if it is not running; pass `--no-launch` to require a session that is already open.

<details>
<summary>Manual configuration</summary>

`solidworks-mcp config` prints a snippet for every client. Examples:

**Claude Code**
```powershell
claude mcp add --scope user solidworks -- C:\Users\me\.local\bin\solidworks-mcp.exe serve
```

**Codex CLI** (`%USERPROFILE%\.codex\config.toml`)
```toml
[mcp_servers.solidworks]
command = "C:\\Users\\me\\AppData\\Roaming\\uv\\tools\\solidworks-mcp\\Scripts\\python.exe"
args = ["-m", "solidworks_mcp", "serve"]
startup_timeout_sec = 60
tool_timeout_sec = 600
```

**Cursor, Windsurf, Gemini CLI, Claude Desktop** (`mcpServers` JSON)
```json
{ "mcpServers": { "solidworks": { "command": "C:\\Users\\me\\...\\python.exe", "args": ["-m", "solidworks_mcp", "serve"] } } }
```

**VS Code** (`%APPDATA%\Code\User\mcp.json`)
```json
{ "servers": { "solidworks": { "type": "stdio", "command": "C:\\Users\\me\\...\\python.exe", "args": ["-m", "solidworks_mcp", "serve"] } } }
```
</details>

## Tools

All lengths are millimetres and all angles degrees, in both directions, whatever unit system the document shows. STL and VRML files are written in millimetres, and `import_file(mesh_units=...)` says what unit an STL is in (default mm). The one exception is `equations`: its values, and numbers without a unit in an expression, are in the document's own units, which the result names.

| Area | Tools |
|---|---|
| Design knowledge | `design_guide` (workflow, tools, multirotor, fixed_wing, fasteners, structures, sheet_metal, materials, release) |
| Session and files | `sw_info`, `new_document`, `open_document`, `import_file` (STEP, IGES, Parasolid, ACIS, STL, 3MF; `replace=` reads a file again whose new revision was saved over the one that was imported, `repair=` mends missing faces, openings and faulty faces), `activate_document`, `save_document`, `export`, `close_document`, `document_settings` |
| Sketching | `start_sketch` (on a plane or face, or a 3D sketch with lines, bent polylines, arcs and splines), `edit_sketch`, `sketch` (line, centerline, polyline with corner radii, rectangle and center rectangle (with corner radius), circle, bolt circle, circle grid, arc, ellipse, polygon (by radius or across flats), slot (straight or on an arc), point, spline, curve from an equation, airfoil (NACA 4 and 5 digit, or a Selig or Lednicer coordinate file), outlines from DXF files, engraved text in any font (straight, round an arc or along an edge or curve), construction geometry, mirrored copies; all or nothing: when one entity of a call is refused, none of it stays; a key that an entity does not take is refused with the nearest one), `list_sketch` (also relations, dimensions and a check of the outline), `modify_sketch` (spline fit-point editing, trim, extend, split, linear and circular sketch patterns, offset, convert model edges, sketch fillet and chamfer, relations and driving dimensions (add and delete), mirror with symmetric relations, move, rotate, copy, delete, construction; also in 3D sketches), `finish_sketch` (optionally fully defined with dimensions; after an edit it lists the features that no longer rebuild) |
| Features | `extrude` (blind, through, up to a face or plane, with an offset if wanted, up to a body or a corner, thin walls, chosen bodies, cuts square to a bent sheet), `revolve` (solid or thin), `sweep` (also hollow, with `thin`), `tube_route` (bent tube, pipe, rod or harness run from corner points and bend radii: developed length, XYZ and LRA bend table, CSV; also reads the table off a modelled or imported tube), `curve` (through points or a file, projected onto faces, or composite: sweep paths and guides), `helix`, `wrap` (engrave, emboss or scribe text and outlines round shafts, cones and other curved faces), `loft` (ends free, square to the profile or tangent to the neighbouring walls), `fillet` (constant, asymmetric, conic, variable with control points, face, full round, setback corners), `chamfer`, `shell`, `draft`, `rib`, `dome`, `hole` (Hole Wizard sizes, or a diameter and head sizes of your own; blind, through everything, or through one wall only), `cosmetic_thread`, `linear_pattern` and `circular_pattern` (with instances left out; circular also to both sides of the seed), `driven_pattern` (table, sketch or curve driven), `mirror`, `ref_plane` (offset, angle, midplane, square to a curve, three points, tangent, parallel through a point), `ref_axis`, `coordinate_system` (origin and axes from numbers or from geometry) |
| Multibody and surfaces | `list_bodies`, `combine` (add, subtract, common), `indent` (press a body into another, which closes round it with a clearance and a wall, or only cut an opening for it), `move_body` (move, rotate, copy), `split_body` (by planes, faces, sketches or surfaces), `delete_body`, `delete_faces`, `move_faces` (offset, shift by a vector, tilt about an edge or axis; also of imports), `convert_to_features` (a whole import as features with dimensions, by FeatureWorks, or single holes, fillets and pockets), `knit_surfaces`, `thicken`, `fill_surface` (meeting its neighbours or tangent to them), `trim_surface`, `replace_face` (put a face of a solid on a surface), `mould_split` (core and cavity: flat, along a parting surface, or along a parting line it finds; says whether the mould opens), `surface` (extrude, revolve, loft, planar, offset, boundary, sweep, ruled, extend, untrim: close all holes of a surface body or single ones) |
| Weldments | `structural_member`, `trim_members` (corners, T-joints, slanted braces, coped round tubes with a cutting template), `end_cap`, `gusset`, `weld_bead` (length and mass by size), `cut_list` (plate sizes, masses, weld beads, saw plan, CSV) |
| Strength by hand formulas | `member_check` (stress, deflection, twist, column, sideways and wall buckling, and margins of safety, by profile size or from an end face of the model), `frame_check` (3D frame analysis of a weldment: reactions, deflection, forces and twist of every member, margins, buckling, natural frequencies), `joint_check` (bolt patterns, preloaded bolts, fillet weld groups, pin lugs), `plate_check` (flat panels under pressure, panel buckling, stress at a hole) |
| Sheet metal | `sheet_metal_base` (incl. gauge tables), `gauge_table`, `edge_flange` (whole edges or tabs, reliefs, also along arcs), `miter_flange` (straight, with a lip, or a drawn profile), `lofted_bend` (transitions such as round to square), `jog`, `hem`, `forming_tool`, `create_forming_tool` (custom punches), `sketched_bend`, `closed_corner` (also broken corners and round, square or slotted corner reliefs), `sheet_metal_gusset` (ribs pressed into a bend), `cross_break`, `convert_to_sheet_metal`, `flat_pattern` (info, bend schedule, flatten, unfold and fold for cuts across bends, DXF/DWG export) |
| Model tree and edits | `list_features`, `dimensions`, `set_dimensions`, `edit_feature` (end conditions and faces to stop at, depths, starts, directions, radii, thickness, pattern counts, angles and gaps, what mirrors and patterns copy, hole sizes, draft angles, sweep and loft definitions, helix pitch, turns and height, how bodies are combined and moved, how far faces are moved, scale factors, wrap depth, rib, dome, thickened and offset surface, gusset and end cap sizes, sheet thickness, flange and hem lengths, bend angles and radii, points of a curve, reference plane and axis references; it names later features the change breaks), `configurations`, `configuration_table` (dash-number families from rows or from an .xlsx or .csv file in the layout of a design table; compares the file with the model, writes the table back; no Excel needed), `equations`, `feature_action` (suppress, unsuppress, delete; per configuration), `undo`, `rebuild` |
| Geometry and checks | `list_faces`, `list_edges`, `recognize_features` (holes, pockets, slots and bosses with sizes and positions, read from the faces of any part, imported ones too), `selection` (what the user has selected, showing things to the user, and pixels of the last screenshot as references), `measure`, `mass_properties` (whole model or chosen components and bodies, about a point or in a coordinate system), `bounding_box`, `check_geometry` (faults, openings of surface bodies and gaps of an import, each with its place), `draft_check` (undercuts and missing draft for a pull direction), `cavity_volume` (what a tank or housing holds up to a level: volume, centroid, mass), `dfm_check` (sheet metal, machined, printed or moulded part against limits you can set, on request with wall thickness, also under the points of drilled holes and behind inside edges, and tool reach; every finding with rule, source, measured value, limit and a face or edge), `tolerance_stack` (worst case, RSS and Monte Carlo: 1D chains, 2D/3D stacks, formulas, GD&T zones, and stacks measured in the model by moving its own dimensions), `screenshot` (with numbered faces, holes or components, or cut open along a plane) |
| Engineering data | `list_materials`, `set_material`, `custom_properties`, `release` (revision, issue files and checksummed release log; dry run, component check, packed assembly set, or an assembly with all its new and changed parts), `release_status` (what is released, whether the issued files are unchanged, and where a file is used) |
| GD&T | `add_datum`, `add_datum_target`, `add_geometric_tolerance` (incl. composite frames and projected zones), `dimxpert` (automatic MBD scheme with the tolerance values you give, single datums, dimensions and frames added or removed, a scheme taken over from another configuration or a copy, changes to single tolerances, and its characteristics as an inspection list in .xlsx or .csv), `annotation_views` (named 3D annotation views), `add_surface_finish`, `add_note` (free, with a leader, or as a flag) |
| Drawings | `create_drawing` (with ISO, ANSI, DIN, JIS, BSI or GB borders and title blocks, or a company .slddrt), `drawing_views`, `edit_view` (move, rescale, configuration, display style, exploded, alternate position, crop, centre marks and centrelines, delete), `section_view` (components and fasteners left uncut, limited depth), `detail_view`, `projected_view`, `auxiliary_view` (each with its own letter), `broken_view`, `breakout_section`, `add_view` (model, exploded assembly or flat pattern), `sheets`, `drawing_dimension` (reference and ordinate dimensions between edges, faces and vertices, hole callouts), `view_dimensions` (list, arrange, move, text, tolerance incl. checked ISO fits with their limits, precision), `drawing_table` (BOM of parts, top level or indented, with balloons, revision block with rows added later and symbols, hole table, general and tabulated dash-number tables, weldment cut lists, bend tables, weld tables, placed clear of views and the title block), `add_weld_symbol`, `drawing_check` (what a checker would mark on the sheet, and what mends it) |
| Assemblies | `insert_component` (one or several, by configuration and rotation), `list_components`, `edit_component` (move, turn, fix, hide, swap the configuration or the file), `list_mates` (what each mate holds, its value and limits, what can still move, and what limit mates may let travel), `add_mate` (including limit, width, symmetric, gear, slot, hinge, rack and pinion, screw, universal joint, cam and path mates), `exploded_view`, `subassembly` (form, dissolve, save out to its own file), `motion_range` (exact positions, ratios, clearances and end stops of a mechanism over its travel), `motion_study` (motors with a constant speed, a set travel, a swing, a table or a formula, gravity, contact between parts, springs), `interference_check` (clashes, also inside sub-assemblies, and clearances), `bom` (parts list with mass budget) |

142 tools and one prompt (`design`) in total. Tools carry MCP annotations (`readOnlyHint`, `destructiveHint`) so clients can approve reads automatically and ask before the tools that close, delete or undo, such as `close_document`, `feature_action`, `configurations`, `delete_body` and `undo`. Editing tools that can also remove geometry (`modify_sketch`, `delete_faces`) do not carry the destructive hint.

### Picking faces and edges

Features need faces, edges and planes, and the model cannot click on the screen. Every tool that takes geometry accepts the same references:

| Reference | Meaning |
|---|---|
| `face:12`, `edge:3` | Index from `list_faces` / `list_edges`. Indices change after every feature, so list again before reusing them |
| `face@50,0,-10`, `edge@0,8,-22` | The face or edge passing through that point (mm). Refused if nothing is within 0.5 mm, so a guess never selects the wrong face |
| `vertex@50,8,0` | The corner at that point |
| `face:Bracket-1/7`, `face@Bracket-1/0,22,0`, `face@Gearbox-1/Bolt-2/0,22,0` | The same, on an assembly component; one inside a sub-assembly is named with its path |
| `plane:Bracket-1/Top`, `axis:Kit-1/Pin-2/Axis1`, `point:Bracket-1/Origin`, `sketch:Bracket-1/Sketch2` | A plane, axis, point, the origin or a sketch inside an assembly component; `point:Origin` is the origin of the document itself |
| `plane:Front`, `plane:Top`, `plane:Right` | The default planes, whatever they are called in your template |
| `plane:Plane1`, `axis:Axis1`, `sketch:Sketch2`, `feature:Boss-Extrude1`, `comp:Bracket-1` | Anything in the feature tree by name |
| `body:Boss-Extrude2` | A solid body of a multibody part, by the name `list_bodies` reports |
| `seg:4`, `pt:2`, `seg@12,5`, `pt@17,7` | Inside the open sketch (`modify_sketch`): a segment or point by `list_sketch` index, or the one nearest a sketch point (mm); in a 3D sketch `seg@x,y,z` and `pt@x,y,z` in model mm |

`start_sketch` reports how the sketch axes map into model space (on the Top plane, sketch +Y is model -Z), and `sketch(coords="model")` takes points in model coordinates directly, so the model never has to work that out itself. A point more than 0.05 mm off the sketch plane is refused instead of projected.

### What the agent sees

Results are compact JSON meant for a language model. A hole call, for example:

```json
{"feature": "M5 Tapped Hole1", "type": "HoleWzd", "volume_mm3": 89250.019, "holes": 2, "table": "iso/tapped", "diameter_mm": 4.2}
```

Every feature reports its rebuild state and the new body volume, so a failed or unexpected feature shows up immediately. `screenshot` returns an image of the SolidWorks window. `export` to STEP returns the protocol read back from the file and the number of solids in it. When Windows is nearly out of memory, which makes SolidWorks fail or crash, every result says so.

## Aerospace and defence use

The server includes controls that a regulated engineering environment usually asks for. They support a compliant process, but they do not make one: AS9100, ITAR, EAR and similar obligations apply to your organisation and its procedures, and no software can certify them.

**Audit trail.** Every tool call, refused ones included, is appended to `<workspace>\audit\audit.jsonl` with the time (UTC), Windows user, host, tool, arguments, active document (before and after the call when it changed) and outcome. A call that could not be recorded is not made. Several clients can share one workspace: their servers take turns writing. Each record carries the SHA-256 hash of the one before it, so editing or reordering records, or deleting one that others follow, breaks the chain:

```powershell
solidworks-mcp verify-audit                 # OK: ...\audit.jsonl: 412 records, chain intact; last record 412 at ..., hash 5e0c...
solidworks-mcp verify-audit --expect-seq 412 --expect-hash 5e0c...    # later: is that record still there, unchanged?
solidworks-mcp verify-release               # are all issued files still what was issued? exit code 1 when not
solidworks-mcp verify-release BRK-1001 --rev B
```

The chain by itself cannot show that records were cut off the end, or that somebody wrote the whole log anew. Keep the number and hash of the last record somewhere else from time to time and check against it, as in the second line (each release manifest records them too, and `verify-audit` checks that every one of them is still in the log), and copy the log to write-once storage if it has to survive a determined administrator.

**Export-control markings.** `custom_properties` sets a marking property (`ExportControl` by default) like any other property, so drawing title blocks can show it. A configuration's own marking goes before the file's. With `--require-marking`, `export` refuses every format of a document without a marking; only pictures of a part or assembly are free, while a picture or eDrawing of a drawing counts as the drawing. Tables that are written as files (cut lists and saw plans, bend tables, cutting templates, configuration tables, inspection lists) follow the same rule, a configuration table for every configuration in it. Every such result echoes the marking it carried. `release` applies the rule to the native files it issues as well: all configurations of the model, and with `components='pack'` every file of the set, suppressed components included, must be marked. A drawing without a marking of its own carries its model's, and needs its own when its models are marked differently. It must show the marking, as whole words, on every sheet that is exported (a note, or a title block field linked to `$PRPSHEET:"ExportControl"`): sheets without it are flagged, and refused under `--require-marking`. Assembly and drawing exports name the models and components whose marking differs, and components whose file could not be read, which `--require-marking` refuses. STEP AP242 exports include the custom properties in the file.

**Data stays local.** The server uses stdio only, opens no network ports, makes no network calls and sends no telemetry. Be aware that the AI model you connect it to does receive tool results (dimensions, feature names, file names, images). If your parts are export controlled, check with your export-control officer that the model and client you use are approved for that data before you connect them.

**File confinement.** Every path an agent gives is resolved inside the workspace (default `%USERPROFILE%\solidworks-mcp`) or a folder added with `--root`. Absolute paths elsewhere, `..` escapes and unlisted network shares are rejected, for opening as well as saving; the shares without contacting their server. Templates follow the same rule, and may also come from the document template folders set in SolidWorks. A document that you opened yourself in SolidWorks from another folder can still be worked on and saved in place, and the result says so. A part from another folder that is only loaded because an assembly uses it is not released with that assembly. An existing SolidWorks file (part, assembly, drawing, block, forming tool) is replaced only with `overwrite=true`. An export, picture or table (STEP, PDF, DXF, PNG, CSV) replaces an older one of the same name and the result says so; when the new one fails, the older one stays. `configuration_table(save_as=...)` and inspection lists, which people write in, also need `overwrite=true`. Only `release` writes in the `releases` folder.

**Read-only mode.** `--read-only` allows only calls that change no model and no file, for design reviews and audits. Tools that both read and change, such as `custom_properties`, `equations`, `configurations` and `sheets`, can still list; documents are opened with `open_document(read_only=true)`; `screenshot` returns its picture but does not save it; `release(dry_run=true)` and `release_status` work.

**Dialogs.** When SolidWorks stops at a message that somebody has to answer, the agent is told what the message says instead of waiting for ever, and the outcome of the call is logged once it is answered.

**No code execution.** There is no tool that runs macros, scripts or arbitrary API calls. Everything the agent can do is one of the 142 tools above.

**Engineering standards.** `document_settings` switches between ASME Y14.5 and ISO drafting standards, `create_drawing` supports third and first angle projection, GD&T is applied to model faces (model-based definition), holes come from the standard Hole Wizard tables rather than hand-drawn circles, `finish_sketch(fully_define=true)` produces fully defined sketches, and `check_geometry` runs the SolidWorks body check before release and names each fault with its place.

**Human review.** Treat the agent's output like a junior designer's: an engineer reviews every model and drawing before it is released.

## Limitations

The tools cover the common path from a blank part to a released drawing. This is what they do not do, or do only in part. [docs/limitations.md](https://github.com/0xFFD/solidworks-mcp/blob/main/docs/limitations.md) has the full list with sizes, exceptions and what to do instead.

- **Needs other software.** SolidWorks Simulation, Flow Simulation, Costing, Routing, Motion analysis and PDM are not used. Hand calculations, single tube runs, Basic Motion and a file-based release stand in for part of them. STEP AP242 with semantic tolerances needs the SOLIDWORKS MBD licence, and turning whole imports into features needs FeatureWorks (Professional and Premium).
- **Moulds and surfaces.** Undercuts are named and refused: no slides, lifters or inserts. Surfaces can go on from their neighbours without a crease, but not curvature-continuous.
- **Tubes.** Bend tables leave out springback and trim allowances.
- **Weldments.** A member is trimmed to one other member at a time. Weld beads have a length and a mass, but add no material to the model.
- **Sheet metal.** Miter flange profiles take no arcs, flanges do not follow arcs that curve into the sheet, cross breaks are only drawn, and the K-factor of an existing part cannot be changed.
- **Sketches and features.** Outlines come in from ASCII DXF, not from DWG. A hole that ends at a curved wall gets a fixed depth. Wrap takes closed outlines and text only.
- **Editing what exists.** `edit_feature` changes most kinds of feature. The plane of a mirror and lofted bends are changed by making the feature again.
- **Design tables.** Families are read from and written to .xlsx and .csv files, which are not linked to the model.
- **Imported geometry.** Free-form shapes stay without features, and converted parts lose mates and drawing dimensions on their old faces. When a new revision of an import is read, nothing follows a face that moved. Repairs of damaged imports say which closed faces are a guess.
- **Drawings.** `drawing_check` finds layout faults and missing or doubled dimensions, but does not judge whether a part is completely or correctly dimensioned. Some texts in hole callouts do not follow the model; a note says which.
- **GD&T and tolerance stacks.** Some kinds of tolerance cannot be put into a DimXpert scheme and go beside it. Fits are checked against ISO 286-1:1988. Annotation views cannot be section views. Form errors and play between parts have to be added to a stack by hand.
- **Assemblies and motion.** Motion studies have motors, gravity, contacts and springs, but no dampers, forces or friction you can set. Limit mates are switched off during a study. `motion_range` is geometry only.
- **Analysis.** The formulas are for sizing and cross-checking, not a substitute for a released stress analysis. Fatigue, stress concentrations in members and the local stresses at joints are not covered.
- **Manufacturability.** The limits of `dfm_check` are rules of thumb unless you give your shop's own. Thickness and reach are sampled, so something small can be missed.
- **Design judgement.** The guide gives rules of thumb and a worked recipe. Strength, vibration, thermal and airworthiness decisions stay with engineers.
- **Data management.** No vault, no locking for several users and no approval routing. `release` checks, stamps and issues files with checksums instead.
- **Seeing and clicking.** The agent works from pictures and data. It does not click in the SolidWorks window and cannot run macros or arbitrary API calls.
- **Platform.** Windows only, one SolidWorks session at a time, and each call is as fast as SolidWorks itself.

Issues and pull requests that close any of these gaps are welcome.

## Configuration

| Flag | Environment variable | Default |
|---|---|---|
| `--workspace DIR` | `SOLIDWORKS_MCP_WORKSPACE` | `%USERPROFILE%\solidworks-mcp` |
| `--root DIR` (repeatable) | `SOLIDWORKS_MCP_ROOTS` (separated by `;`) | none; extra folders tools may read and write |
| `--read-only` | `SOLIDWORKS_MCP_READ_ONLY=1` | off |
| `--require-marking` | `SOLIDWORKS_MCP_REQUIRE_MARKING=1` | off |
| `--marking-property NAME` | `SOLIDWORKS_MCP_MARKING_PROPERTY` | `ExportControl` |
| `--audit-log FILE` | `SOLIDWORKS_MCP_AUDIT_LOG` | `<workspace>\audit\audit.jsonl` |
| `--no-audit` | `SOLIDWORKS_MCP_NO_AUDIT=1` | audit on |
| `--no-launch` | `SOLIDWORKS_MCP_NO_LAUNCH=1` | start SolidWorks when needed |

## Tested with

- SOLIDWORKS 2026 SP4 on Windows 11 Pro, Python 3.12, MCP Python SDK 2.3.
- Every tool, driven through the MCP protocol over stdio: the bracket above, a revolved titanium pin with a cosmetic thread, a shelled and drafted plate with patterned and mirrored clearance holes, 100 degree countersinks, drilled holes, a sweep and a loft, and a plate and pin assembly with mates and an interference check (1124.9 mm³ found when the pin was pushed into the plate).
- The security controls: read-only mode, blocked exports without a marking, paths outside the workspace, and audit tampering.
- Independent agents (Claude Code in headless mode, restricted to this server's tools) given only "Build an interceptor drone frame." and "Design the main wing for a small fixed-wing interceptor UAV.", as described above. Claude Code was run with both a large model and Claude Haiku. Codex CLI 0.160 with an OpenAI model was run end to end on a quadcopter frame request, as described above.
- STEP AP242 needs the SOLIDWORKS MBD licence. Without it `step_ap="auto"` falls back to AP214 and says so; this path is the one that was tested.
- Other SolidWorks versions: the server loads whichever type library the running SolidWorks registers, so 2021 and newer should work. They have not been tested yet, and reports are welcome.

## Development

```powershell
git clone https://github.com/0xFFD/solidworks-mcp; cd solidworks-mcp
uv sync
uv run pytest            # unit tests run anywhere; integration tests run when SolidWorks is installed
uv run ruff check src tests
npx @modelcontextprotocol/inspector uv run solidworks-mcp serve --workspace C:\temp\swmcp
```

The integration tests need several GB of free memory, so run them one file at a time on a small machine. They start the server over stdio exactly as a client does, build parts in a temporary workspace, check volumes, hole positions, STEP contents, drawings and the audit chain, and close only the documents they created.

Project layout: `server.py` (MCP server and instructions) · `registry.py` (tool decorator, path policy, audit hook, read-only gate) · `com.py` (COM thread, type library loading, unit conversion) · `dialogs.py` (what SolidWorks is asking when it does not answer) · `geometry.py` (face and edge descriptors, entity references, component placement) · `shapes.py` (rounded outlines, airfoils, formulas, mirroring, faults of an outline, sections and buckling) · `frame.py`, `joints.py`, `plates.py` (strength by hand formulas, without SolidWorks) · `fits.py` (ISO 286 fits) · `dxf.py`, `tables.py`, `gauge.py`, `mesh.py` (reading DXF outlines, .xlsx and .csv tables, gauge tables and mesh files) · `pmi.py`, `relink.py`, `whereused.py` (tolerances in exported files and inspection lists, new revisions behind an import, where a file is used) · `heal.py`, `missing.py`, `featureworks.py` (what is wrong with an import and mending it, missing faces worked out from the edges round the gap, a feature history for an import) · `stack_model.py` (tolerance stacks measured in the model) · `followers.py`, `motor_laws.py`, `study_loads.py` (path mates that turn, motors that follow a law, gravity, contact and springs) · `xpert.py` (what a face is to DimXpert) · `vtable.py`, `callout.py` (names of annotation views and sizes inside hole callouts, which are out of reach of ordinary COM calls) · `tools_guide.py` (design knowledge and recipes) · `data/aerospace materials.sldmat` (bundled materials) · `tools_*.py` (the tools, one module for each area) · `audit.py` (hash-chained log) · `install.py` (client configuration) · `cli.py`.

A few things about the SolidWorks API that this code handles and that are easy to trip over if you extend it:

- All COM calls run on one dedicated thread, because SolidWorks objects cannot be shared between threads.
- SolidWorks does its idle work after every single call from another process, which costs about 10 ms each time. Every tool call sets `ISldWorks.CommandInProgress` while it runs, which brings that down to 0.2 ms. The property counts: two times `True` needs two times `False`.
- Methods with by-reference outputs return a tuple (`Save3` gives `(ok, errors, warnings)`), and a tuple is always true.
- Interfaces are early bound from the type library, so 27-argument calls like `FeatureCut4` work directly and zero-argument methods are not mistaken for properties.
- Constant-radius fillets need the feature definition API since SolidWorks 2020; `FeatureFillet3` silently returns nothing.
- Hole Wizard places holes at the approximate pick point and sometimes on a neighbouring face. The `hole` tool selects the face entity, then moves every centre to its exact coordinates in the hole's position sketch and refuses positions that are not on that plane.
- `IGtol.SetFrameSymbols2` takes symbol codes as text (`<IGTOL-POSI>`, `<MOD-MMC>`). Numeric enum values are accepted without error and produce an empty frame.
- Plain STEP export cannot write AP242; that goes through `PublishSTEP242File2`, which only accepts a `.stp` file name.
- Hole Wizard ignores the fit of a plain hole and takes some sizes for others (`Ø4` for Ø0.4, `Ø5` from the tap drill table for Ø47). The `hole` and `edit_feature` tools compare the diameter with the one asked for before they apply it.
- Some properties fail inside SolidWorks (an access violation, which it survives) when they do not apply: `ThruTapDrillDiameter` and `HoleDepth` of a hole definition that has no feature yet, and `IExtrudeFeatureData2.GetFace`. Catching the error is not enough; do not read them.
- Some objects live only as long as the one they came from: the face of an `IFaceHatch` is gone once the hatch is released, and reading it then gives 'disconnected' (0x80010108) although SolidWorks runs on. Keep the parent in a variable.
- `IModelDocExtension.GetDependencies` answers 'Bad variable type' from another process; `ISldWorks.GetDocumentDependencies2` works. Writing a custom property does not mark the document as changed (`SetSaveFlag` does), and `CloseDoc` on a part that an open assembly uses only closes the window.
- Never ask for a curve-driven pattern with SolidWorks' own equal spacing (`EqualSpacing1`): it can keep SolidWorks busy for good. `driven_pattern` measures the curve and gives the spacing.
- Many calls return success and do nothing (the distance of a move-face feature, the radius of a base bend, a face replaced by a small surface). Check the model afterwards, not the return value.
- When Windows runs out of memory (main memory plus page file), `OpenDoc6` returns nothing without saying why, and SolidWorks can crash in its own warning about it.

## License

MIT. SOLIDWORKS is a registered trademark of Dassault Systèmes SolidWorks Corporation. This project is not affiliated with or endorsed by Dassault Systèmes.
