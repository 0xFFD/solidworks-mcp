# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added
- Export-control markings follow the data: a drawing without its own marking takes its model's; a PDF, DXF or DWG of
  a marked drawing whose sheets do not show the marking text is flagged (refused under `--require-marking`); an
  assembly export names the components marked differently from the assembly (an ITAR part in an EAR99 assembly,
  unmarked parts); and `release` reports these export warnings.
- `create_drawing` without a scale picks the largest standard scale (ISO 5455) at which the standard views, with
  room for dimensions and half the area to spare (sections, tables, notes), fit inside the border and
  clear of the title block, and lays them out (SolidWorks' own choice is often a size or two small: a 300 mm part on
  A3 came out at 1:5, now 1:2). The scale used is reported.
- `equations(set={name: expression})` changes an equation or global variable by name (or adds it; an empty
  expression deletes it), and equations that name a variable that no longer exists are flagged (they evaluate to 0).
- `list_materials` search understands everyday names: 'carbon fibre' finds the CFRP laminates, 'kevlar' aramid,
  'fibreglass' the glass laminates, 'titanium' the Ti- alloys.
- `drawing_table(kind='general', dimensions=..., configurations=[...])` tabulates only the chosen configurations
  (the dash numbers, without Default), in the given order.
- `drawing_table(kind='cut_list')` puts a weldment cut list (item, quantity, description, length) on the drawing, and
  structural members, end caps and gussets now describe their cut list items (e.g. 'SQUARE TUBE 40 X 40 X 3',
  'END CAP 3 THK').
- `release` issues `flat_dxf` (the sheet metal flat blank with bend lines) alongside the other files.
- `release` releases a part or assembly and its drawing at a revision without PDM: order and rebuild checks,
  Revision/ReleaseDate/ApprovedBy stamped, the revision row added, issue files and native snapshots written to
  `releases/<part number>/<revision>/`, and every file logged with its SHA-256 checksum.
- Non-linear tolerance stacks: `tolerance_stack(expression=...)` takes the result as a formula of named
  contributors (linkages, angles, radii), derives each sensitivity from it and adds a Monte Carlo run (spread,
  0.135/99.865 % points, fraction inside the requirement). The formula is checked so it cannot run code.
- Engraved text round an arc: `sketch` text with `arc={center, radius, angle, direction}` places each measured
  character along the circle, centred on the angle (part numbers and serials on flanges and round housings).
- `view_dimensions(arrange=True)` also moves diameter and radius dimensions, datums and tolerance frames that sit on
  a view into free space (re-measured after each move, since dimension text re-flows along its leader).
- `mould_split(parting_surface=...)` splits the mould halves along a stepped or curved parting surface (a surface
  body through the part's parting line) instead of the flat plane.
- `dimxpert(action='set_tolerance')` changes the plus/minus tolerance of DimXpert size and location annotations
  one by one, checked against what DimXpert then reports.
- `create_forming_tool` makes a forming tool (.sldftp) from a modelled punch with its stopping face and optional
  faces to remove (pierced forms), for stiffening beads, joggled tabs and dimples the design library lacks.
- `miter_flange(lip=...)` adds a return lip along the top of the flange, turned out (a Z section) or in over the part,
  mitred at the corners like the flange.
- Variable fillets along a chain of connected edges: `fillet(kind='variable', vertex_radii=[{vertex, radius}])` sets
  the radius at every vertex (fairings, transitions); each radius is set on its vertex and read back.
- `tolerance_stack` handles 2D and 3D stacks (each contributor's angle to the result, or its sensitivity) and
  geometric tolerances (position, profile, runout and other zones, with MMC bonus), and no longer needs an open
  document when every contributor is given as numbers.
- Explode steps along a reference: `exploded_view` steps can move along an edge or axis or square to a planar face
  (fasteners out along their own axis, panels off a skin), and the result reports how far each component moved.
- Sheet formats: `create_drawing(sheet_format=...)` and `sheets(action='add', sheet_format=...)` put a border, zones and
  title block on the sheet (ISO, ANSI, DIN, JIS, BSI or GB for the paper size, or a company .slddrt); the title
  block's position is reported.
- `edit_feature` re-bases reference planes (new references, offset, angle, side) and reference axes (new
  references), so datum planes follow a changed datum scheme; features built on them update.
- Driving dimensions in 3D sketches: `modify_sketch` dimension ops give true lengths and point distances
  (placed with `at:[x, y, z]`), so routes can be fully defined and later driven with `set_dimensions`;
  `list_sketch` reports 3D sketches in model coordinates (it used to drop z).
- `subassembly(action='save_out')` saves a virtual sub-assembly (or virtual part) to its own file, which the
  assembly then references, so kits and installations can be released as separate documents.
- `member_check` substantiates a straight member by hand calculation: section properties of the generated
  profiles (principal axes for angles), unsymmetric bending stress, deflection, average shear, Euler or Johnson
  buckling and margins of safety on yield, ultimate and buckling with chosen factors (no Simulation licence needed).
- Path mates: `add_mate(type='path', path_orientation='free'|'fixed')` keeps a component vertex on a curve (an assembly sketch line, arc or spline,
  or an edge) as a point-on-curve coincidence, since SolidWorks' own path mate has no API; a chain of curves is
  fitted with one spline (deviation reported).
- `mould_split` makes core and cavity blocks for a part with a flat parting line (layup tools, moulds, casting
  patterns), optionally scaling the part for shrinkage; the halves and the part add up to the block.
- `motion_study` drives an assembly with rotary (rpm) and linear (mm/s) motors in Basic Motion and reports how far
  each component moved and turned at chosen times (each read as the end of a solve to that time, since the
  stored frames are coarse and Calculate returns before solving), then puts the model back as it was.
- `trim_members(corner='end')` trims or extends members to a boundary member at T-joints, moving each member's end
  face onto the boundary's facing face; the cut list follows.
- `fill_surface` patches a closed loop of edges (optionally knitting into a solid) and `trim_surface` trims a surface
  with another and keeps the piece holding a given point; surface edges are now addressable as `edge@x,y,z`.
- Direct editing: `delete_faces` removes and heals faces (holes, pockets, fillets; the halves of split cylinders
  on imports are found automatically) and `move_faces` offsets faces, on native and imported bodies alike.
- `knit_surfaces` joins surface bodies, into a solid when they enclose a volume, and `thicken` turns a surface
  into a solid skin (both need the bodies selected with mark 1, and knitting a solid needs the gap filters on).
- Setback fillets: `fillet(setback=[{vertex, distance}])` blends corners where three or more filleted edges meet
  (SolidWorks only takes setbacks with tangent propagation off); a refused setback leaves no fillet behind.
- `sheet_metal_base(k_factor=...)` sets the part's K-factor (through the template sheet metal feature, the only
  one SolidWorks honours); a gauge table's K-factor is applied automatically and `flat_pattern` reports it.
- `jog` steps a sheet off its plane by a given offset with two opposite sketched bends, solving their spacing
  until the measured offset matches (joggles over doublers and flanges).
- `drawing_table(kind='general')` inserts a table of given cells, or a tabulated dash-number table of the model's
  configurations from chosen dimensions.
- Gauge tables without Excel: `gauge_table` reads SolidWorks .xlsx gauge tables directly, and `sheet_metal_base(gauge=...)`
  takes thickness and an allowed bend radius from them.
- `configuration_table` builds or updates dash-numbered configurations from rows of dimension values, suppressed
  features and properties, reads every configuration back and exports the table as CSV (a design table without Excel).
- `modify_sketch` ops `spline_tangent` (tangent angle and weight at a fit point) and `picture` (a scaled reference
  image for tracing legacy drawings), and `block` takes `save_as` to write a .sldblk file, which `insert_block` places again in any sketch.
- `annotation_views` lists a model's 3D annotation views and creates new ones facing a standard direction,
  moving chosen datums and feature control frames into them (MBD presentation).
- `modify_sketch` op `block` makes a sketch block from items and places copies of it at given points.
- `edit_feature` edits lofts (replace, add or reorder profiles; close) and swaps a sweep's profile or path sketch.
- `forming_tool` places design-library forming tools (dimples, embosses, flanged holes, louvres, lances, ribs)
  exactly on a sheet metal face, refusing placements that run off the sheet.
- `tolerance_stack` computes worst-case and RSS limits of a one-dimensional dimension chain (clearances, gaps,
  grip lengths) from model dimensions and their tolerances or given values, and checks a requirement.
- `modify_sketch` ops `set_point` (a point at exact coordinates; spline fit points reshape the spline through
  them) and `spline_insert` (add a fit point), for fairings and airfoil sections.
- `subassembly` forms a new sub-assembly from chosen components (kits and installations for the indented BOM)
  or dissolves one, checking that no component moved.
- Relations in 3D sketches: `modify_sketch` takes `seg@x,y,z` / `pt@x,y,z` (model mm) and the `along_x`, `along_y`,
  `along_z` relations.
- `trim_members` trims or extends weldment members from separate sketches to meet at mitred or butted corners.
- `view_dimensions(arrange=true)` packs a view's linear dimensions in rows by size (chained dimensions share a
  row), spaced for their text and kept clear of neighbouring views and the sheet edge.
- Radial explode steps: `exploded_view(steps=[{components, radial: true, distance}])` moves a ring of parts
  straight out from its centre axis (fastener patterns on flanges and bulkheads).
- `hole` drills curved faces too: radial holes in tubes and shafts are placed exactly and square to the
  surface (one Hole Wizard feature per hole), and checked against the requested point.
- `miter_flange` runs one flange along a chain of connected edges with mitred corners, from a profile
  generated square to the sheet at the free end of the chain.
- `add_geometric_tolerance(unequal=...)` adds the ASME Y14.5-2018 unequally disposed profile modifier
  (e.g. `0.4 Ⓤ 0.1`).
- `dimxpert` applies an automatic DimXpert scheme (geometric or plus/minus, prismatic or turned) from chosen
  datum faces and reports each annotation with its nominal and tolerance, for model-based definition; `list`
  and `clear` read and remove it.
- Cam mates: `add_mate(type="cam")` keeps a follower face, edge or vertex on a cam's closed chain of tangent
  faces (picking any one face of the lobe). A plain or eccentric cylinder is refused, because SolidWorks crashes
  on it; use a tangent mate there.
- Weldment `end_cap` (caps every open tube end, or chosen ones, with inset, inward placement and corner
  chamfers) and `gusset` (triangular or polygonal corner plates, placed at either end or the middle of the corner).
- Sketch editing: `list_sketch` lists the segments and points of a sketch, and `modify_sketch` trims, offsets,
  converts model edges, adds sketch fillets and chamfers, relations and driving dimensions, and moves, rotates,
  copies, deletes or toggles construction on individual entities. Sketch items are addressed as `seg:N`, `pt:N`,
  `seg@x,y` or `pt@x,y`.
- `edit_feature` redefines existing features: extrude and cut end conditions (blind, through all, mid plane,
  up to next), depths, second direction and flip side; revolve angle; fillet radius and edges; chamfer distance;
  shell thickness; pattern counts and spacing.
- `configurations` lists, adds (including derived configurations), activates and deletes configurations, and
  `set_dimensions` and `feature_action` take `configurations` to change only some of them. With the existing
  per-configuration `set_material` and `custom_properties` this gives dash-numbered part variants.
- `helix` creates helices and spirals from a sketched circle and reports the start point and tangent, so a
  profile can be swept along it for springs, coils and modelled threads.
- 3D sketches (`start_sketch(on="3d")`) with lines, polylines, 3-point arcs, splines and points in model
  coordinates, for sweep paths, tube runs and harnesses. A 3D polyline takes a bend `radius` (one value or one
  per point), so a swept round section gives a bent tube with exact bend arcs.
- Multibody parts: `list_bodies`, `combine` (add, subtract, common) and `move_body` (move, rotate, copy), and
  `body:Name` references so linear and circular patterns and mirror can repeat bodies.
- Sketch text takes a `font` and `bold`.
- Sheet metal: `sheet_metal_base` (flat blanks from closed outlines, formed sections from open profiles),
  `edge_flange` (any angle, bend position, radius and K-factor; the flange profile is generated from the
  edge) and `flat_pattern` (thickness, radius, K-factor, bend count and flat blank size; flatten and fold;
  DXF/DWG export of the blank with bend lines, subject to the export-control marking check).
- Drawings: `detail_view`, `projected_view` (placed clear of other views), `auxiliary_view`, `add_view` (any
  model view or a sheet metal flat pattern with bend lines and notes), `sheets` (add and activate sheets),
  `drawing_dimension` (reference dimensions between model edges in a view) and `drawing_table` (bill of
  materials with balloons, revision block with revision rows, hole table with tags and callouts).
  `section_view` takes `points` for half, offset and aligned sections along a cutting path with corners.
  `view_dimensions` lists the dimensions of a view with values, tolerances and positions, moves them, and
  sets tolerances (symmetric, bilateral, limit, min, max, basic, and ISO fits such as H7/g6 with or without
  the limit values) and decimal places.
  `broken_view` shortens long parts between two model points, and `breakout_section` cuts away a circular
  region of a view to a depth to show bores and pockets.
  `drawing_views` lists the sheets, and `section_view` reports the number of cut faces and warns when the
  cutting line misses the part.
- Assemblies: `add_mate` adds limit distance and limit angle mates (travel stops), width, symmetric, gear,
  slot, hinge, rack and pinion, screw (lead set exactly) and universal joint mates, and `exploded_view` builds exploded views from steps that move and rotate along and about the assembly axes, then shows or
  collapses them.
- GD&T: composite position and profile frames (`composite`), projected tolerance zones (`projected_zone`),
  all-around, all-over and between modifiers on profile tolerances (`applies_to`, `between`),
  `add_datum_target` (point, circular and rectangular targets), and datums and frames on assembly components.
  Drawings import datum targets.
- `fillet` makes asymmetric (`distance2`) and conic (`conic_rho`) fillets, and takes `kind`: variable radius along an edge, face fillets between two face sets, and full round
  fillets, each checked to have changed the part.
- Sheet metal `hem` (closed, open, teardrop, rolled, double) and `sketched_bend` (bend along sketched lines,
  with the fixed side chosen by a point).
- `split_body` (by planes, faces, sketches or surface bodies; refuses tools that do not cut), `delete_body`
  (delete or keep bodies) and `surface` (extruded, revolved, lofted, planar and offset surface bodies, listed
  by `list_bodies` and usable as `body:Name` split tools).
- `edit_feature` also resizes Hole Wizard holes (keeping their positions and table), changes hole depth and
  end condition, draft angles, chamfer angles, and the diameter and twist of circular-profile sweeps.
- `modify_sketch` also extends and splits segments and makes linear and circular sketch patterns.
- `driven_pattern`: table-driven (a list of coordinates), sketch-driven and curve-driven feature patterns.
- `hole` takes positions on several faces in one call and makes one Hole Wizard feature per face.
- `closed_corner` closes the corner gaps between flanges of sheet metal boxes and trays.
- `convert_to_sheet_metal` turns a uniform-thickness solid, such as an imported STEP bracket, into sheet metal
  with bends so its flat blank can be reported and exported.
- Weldments: `structural_member` builds tube, bar, angle and channel members along 2D or 3D sketch lines with
  mitred or butted corners, splitting branched frames into member groups. Profiles are generated from their
  dimensions, so the optional SolidWorks profile library is not needed. `cut_list` gives quantities, cut
  lengths and end angles for the fabrication BOM.
- `design_guide('sheet_metal')`: bend radii for 5052, 6061, 2024 and 7075 aluminium, stainless and
  titanium, K-factors, flange and hole-to-bend rules and an avionics tray recipe.

### Fixed
- A rounded polyline refused corner radii that fit (#2, fixed in #3 by Alper-YLMZ): each corner was allowed half of
  each of its sides, however little its neighbour took, so one R6 corner on a 10 mm square was 'too large', and so was
  R6 beside R3. The corners at the two ends of a side now share its length, for the bends of a 3D polyline as well,
  and the error names the corners, what their arcs need and how long the side is, in mm (it gave the radius in metres).
- `tolerance_stack` with numbers only (no model dimensions) connected to SolidWorks before doing the arithmetic: it
  started SolidWorks, or failed where it is not installed or not running under `--no-launch`. It now connects only to
  read a dimension from the model. Its unit tests had been failing on CI since they were written; unit tests are now
  refused a connection everywhere, so one that needs SolidWorks fails on the developer's machine too.
- SolidWorks started by the server could stop during startup with 'Failed to load Microsoft .NET Framework.' and
  close: a SolidWorks started through COM inherits the server's environment, and an MCP client starts its servers
  with a short list of variables that has `SystemRoot` but not `windir`, which .NET's WPF needs. Behind that message
  the half-started SolidWorks still took calls, and it closed with the work in it once the message was answered.
  The server now sets `windir` before it starts COM. A SolidWorks that was already running when the server
  connected was not affected.
- On a SolidWorks installed in a language other than English, `add_view` failed for every orientation and
  `create_drawing` left out the isometric view without a word (#1): SolidWorks only knows the standard views by
  their translated names ('*Isometric' is '*等角投影' in Japanese). The names are now read from the model, `screenshot`
  picks its view by ID, `drawing_views` reports standard orientations in English whatever the language, and
  `create_drawing` warns if the isometric view could not be made.
- Other places that went by English names, and so missed on a SolidWorks in another language, now go by type or ID:
  the sketch origin (`finish_sketch(fully_define=true)`, relations and dimensions to 'origin'), the revision table's
  columns (`drawing_table(kind='revision')`, `release`), the BOM's part number column, the title block's drawing
  number link, the sheet's property view when a sheet format is applied, and the hole table `edit_feature` infers
  for a Hole Wizard hole.
- `cut_list` and the member descriptions no longer depend on the English names of a cut list item's properties:
  they are read by the keyword SolidWorks links each one to ("LENGTH@@@..."), members are told from plates by the cut
  list type, and where the properties still cannot be told apart the cut length and end angles are measured from
  the member's body. Values with a decimal comma are read correctly.
- `motion_study` goes back to the Model tab under its translated label, checks that the study is no longer active,
  and warns when SolidWorks stayed on the study (edits would otherwise go into the study).
- `add_view` and `create_drawing` take `model` as the name of an open document too; a bare file name was only looked
  for in the workspace folder, and reported missing there when the model was open from another folder.
- A changed dimension, equation or DimXpert tolerance could leave the geometry as it was: SolidWorks (seen on 2026
  SP4.1) can report a rebuild as done and still need one. Every rebuild now checks, and forces a full rebuild when
  the model is still out of date, so `set_dimensions`, `equations` and `dimxpert(action='set_tolerance')` take effect.
- A constant fillet with a radius wider than a flat face beside its edge (R30 on a 10 mm thick edge) was built
  without comment, though SolidWorks then swallows the whole face; `fillet` now warns with the face's width.
- A section view with no room in line with its parent was put off the sheet, and the isometric view could land on a
  wide side view; both now go to the nearest clear space inside the border (in line with the parent where it can),
  and `section_view` warns when the sheet has none.
- Two open files with the same name (in different folders) were told apart by title only, so a tool could act on
  the wrong one (a drawing of the other part); documents are now activated and closed by path, a name that matches
  both is refused, and `open_document` explains a name clash instead of returning error 65536.
- `insert_component` left every inserted part open in its own window after the assembly was closed, so parts piled
  up and a later file with the same name could not be loaded; the window is closed once the part is in the assembly.
- `feature_action(suppress)` on an assembly component reported success and changed nothing; components are now
  suppressed (or unsuppressed) in each requested configuration, checked, with the active one restored.
- Engraved text with a font that is not installed was drawn in a substitute font without notice; the font is now
  checked against the installed fonts and a misspelt name gets suggestions.
- `hole(size='Ø4', fastener='drill')` silently drilled Ø0.4 and 'Ø10' was refused: whole drill sizes are now written
  as the tables have them ('Ø4.0'), other spellings are tried where SolidWorks refuses one, and a hole is kept only
  when its size is the one asked for (otherwise nothing is created and the error says what SolidWorks offered).
- STL and 3MF imports came in as graphics bodies (no mass, measurement or mates); they are now solids by default
  (`import_file(mesh_as=...)` for surface or graphics), and Parasolid imports, which opened without a window and
  left no active document, are shown and activated.
- Exporting an assembly to STL failed ('failed: 0'): SolidWorks wrote one file per component elsewhere. The
  assembly now goes out as one STL or 3MF file.
- BOM balloons could land on a view or a dimension; after a BOM with balloons they are moved into clear space,
  and dimensions count with their extension lines and arrows when other annotations are placed around them.
- `edge_flange` on edges that meet at corners (a box or tray in one call) made overlapping flanges: a faulty
  body with an 'unknown' warning, and corners that could not be closed. Such edges are now built as groups
  with no shared corner, one after another, so SolidWorks trims them; `closed_corner` then works. Edge flanges,
  miter flanges and hems warn when the body check finds faults afterwards.
- `motion_study` reported no motion at all for an assembly with limit mates (Basic Motion cannot solve with
  them); they are now off during the study and back on afterwards, reported with their ranges, and an angle
  limit that the motion passes is flagged with the time.
- `delete_faces` needed every face of a counterbored or countersunk hole and failed otherwise; one bore face now
  removes the whole hole (counterbore, countersink, floor and split halves), while a boss around a hole stays.
- `dimensions` listed a sketch's dimensions again (twice) under the feature built on it; each is listed once.
- `create_drawing` left a part's DimXpert scheme (MBD dimensions and tolerances) off the drawing; the model's
  annotation views are now imported with the other model items.
- When a sketch failed or came out empty, the next extrude, revolve or other sketch feature silently reused the
  previous sketch that another feature had already consumed (cutting the part wrongly); the latest sketch is now
  refused when it is already in use, unless it is named on purpose.
- The title block's drawing number showed the file name; with a sheet format and a model part number
  property it now shows the part number (on added sheets too).
- Drawing BOMs listed file names in the PART NUMBER column; when the parts carry a part number property
  (PartNo, PartNumber, ...) the column now shows it.
- `hole(fastener='tapped')` without `kind='tapped'` failed with a misleading size error; a tapped table now makes
  a tapped hole, and a tapped hole with a clearance table is refused clearly.
- Section and projected views were placed up to the sheet edge and could cover the title block or tables; they
  now stay inside the format's border and treat the title block and tables as occupied (a projected view that
  must run past the border on its projection line is reported).
- Views added without a position (`add_view`, `detail_view`, `auxiliary_view`) were centred on fixed points of the
  whole sheet and could land on other views, tables, the title block or the border; they now go to clear space
  inside the drawing area once their size is known.
- `create_drawing` with a set scale pushed the views up to the sheet edge, over the sheet format's border and
  zone labels; they now stay inside the border and move up or left off the title block when it is in the way.
- The drawing area of a sheet format counted title block fields near the bottom as zone labels, so placement
  stayed 30 mm clear of the bottom border; only the repeating zone labels are used now.
- `create_drawing` put every datum symbol and feature control frame into each view that could show it, often on
  top of the geometry or outside the border; each is now shown once (in the first orthographic view) and moved
  clear of views, tables, the title block and each other, inside the format's border.
- Engraved text was spaced from a fixed table of character widths, so proportional fonts came out uneven;
  each character is now measured from its outline and the next one placed a set gap after it.
- `list_sketch` gave a 3D arc the same start and end point (its whole circle's), and dimensions placed by default
  on one went to the wrong spot; arcs now report their own ends and midpoint.
- After a dimension SolidWorks refused (in a drawing or a sketch), the next valid one failed too because the
  dimension tool stayed active; it is now ended after a failure.
- `auxiliary_view` could land on top of another view (SolidWorks keeps it on its projection line); it now slides
  out along that line until clear, or is placed unaligned in free space when the line runs off the sheet.
- Tables added without a position were stacked on the sheet's table anchor, on top of views and of each other;
  they now go into free space clear of views, other tables and the title block (revision blocks top right).
- Drawing screenshots cut off the right of the sheet when the window's shape differed from the image's; the
  whole sheet is now framed.
- A missing sheet format made SolidWorks open its Sheet Format/Size dialog and wait for a click; formats are
  checked first and new drawings are created with SolidWorks' interactive prompts off.
- A sketch relation that conflicted with existing ones was added anyway and left the sketch over-defined;
  it is now taken back out and reported.
- `create_drawing` imported model dimensions into every view that could show them, so the same dimension
  appeared two or three times; each is now shown once.
- A failed `edge_flange` left its profile planes and sketches in the tree (deleting them in one selection
  missed some); they are now removed one by one.
- A `center_rectangle` drawn inside another on the same centre was pulled to the outer rectangle's proportions
  by its construction diagonals, so rectangular tube profiles had a distorted inner wall (40x30x3 came out
  369 mm2 instead of 384). Centre rectangles are now drawn from their corners, and cached generated profiles are
  rebuilt.
- `screenshot` crops to the model, so parts away from the origin are no longer small and off-centre
  (SolidWorks' zoom to fit also frames hidden reference geometry).
- `set_dimensions` treated unitless dimensions such as pattern instance counts as millimetres, so setting a
  count of 6 set it to 0.006. `dimensions` now reports their unit as `count`.
- `set_dimensions` no longer closes a sketch that is open for editing, and says why SolidWorks rejected a
  value (for example outside a limit mate's range) instead of always blaming a driven dimension.
- `list_edges` could report a `mid` point off the edge when the edge runs against its curve's
  parameter direction, so `edge@` references built from it failed. Every reported midpoint now lies on
  its edge.
- `section_view` drew its cutting line in sheet coordinates inside the view's own sketch, so the line
  landed beside the part and the section showed no cut. It now cuts where asked.
- `create_drawing(model=...)` failed when the model was not open; it is now loaded first.
- `insert_component` and drawings reported only "Could not load" when another open document had the same file
  name; they now name that document and say how to resolve it.
- `create_drawing(scale=...)` was overridden by SolidWorks' automatic view scale; the requested scale is now
  applied after the views are made and the views are moved back onto the sheet (with a warning when they
  cannot fit).
- Section views are placed in the first free gap beside their parent view inside the sheet, clear of its
  dimensions, instead of after the last view in the row (which could push them off the sheet). The bracket
  drawing in the README was regenerated with the corrected section.
- Fixes from a review of this release: detail views drew their circle at the wrong size on views not at 1:1;
  `add_view` ignored its scale; datum targets and frames on assembly components that are not at the origin
  failed or were placed away from the part; an invalid composite tolerance left a half-made frame behind;
  `edit_feature(spacing2=...)` could change direction 1 when both spacings were equal; thick channel profiles
  were accepted and cached; `sketched_bend` failed when its sketch was still open; sketch dimensions set by
  `modify_sketch` applied to the active configuration only; and a multi-face `hole` call that failed part way
  left the holes already made.
- Features created in sheet metal parts were not found after creation (the flat pattern stays last in
  the tree), which made `ref_plane`, `shell`, `ref_axis` and `loft` report failure there.

## [0.2.0] - 2026-10-11

Design from a one-line request: an agent told "build an interceptor drone frame" can now plan and
build the parts and assembly without further guidance.

### Added
- `design_guide`: workflows, sizing rules, standard mounting patterns, fastener tables, structural and
  manufacturing rules, material choices and release checks, plus a step-by-step recipe for a
  multirotor frame that was verified end to end. A `design` MCP prompt starts the same workflow in
  clients that show prompts.
- Sketch entities: polylines with corner radii (any rounded outline), bolt circles, hole grids, NACA
  4-digit airfoils, ellipses and engraved text, and a `mirror` option on every entity for symmetric
  parts.
- `bom`: parts list of the active assembly with quantity, part number, description, material and a
  mass budget.
- Screenshots hide planes, axes, origins and sketches by default (`clean`).
- `edit_sketch` to reopen an existing sketch, and `import_file` for STEP, IGES, Parasolid, ACIS, STL
  and 3MF models of bought-in parts.
- A bundled `aerospace materials` database with generic CFRP laminates, aramid, G10/FR4 and
  engineering polymers (PA12, PA12-CF, PETG, PC, PEEK-CF30), GFRP, foam cores (PMI, PVC, XPS, EPP)
  and balsa, installed into the existing custom
  material folder the first time one is used. SolidWorks settings are not changed.

### Tested
- Independent Claude Code agents with only this server: "Build an interceptor drone frame." (four parts
  and an assembly in 117 calls) and "Design the main wing for a small fixed-wing interceptor UAV."
  (swept, tapered, lofted NACA wing with spar bore in 35 calls). The frame agent found a prop-disc
  clearance flaw in the recipe, which is fixed, and the guide now states the clearance rule.
- The frame request repeated with Claude Haiku: same assembly, 109 calls, three recovered errors.
- Codex CLI with an OpenAI model built a 5 inch quadcopter frame from one sentence in 30 calls. It
  declines requests that say "interceptor" on its own policy grounds.
- `set_material` takes `material=` as well as `name=`, and accepts a name that matches exactly one material up to its suffix ('6061-T6' ->
  '6061-T6 (SS)') and reports the match.

### Fixed
- Faces, edges and points on assembly components are reported and matched in assembly coordinates
  (they were in the component's own coordinates).
- `insert_component` puts the component origin at `position`; SolidWorks centres the bounding box there.
- `extrude(end='through_all_both')` works for cuts, and a cut that finds no material is retried in the
  opposite direction.
- Lofts between single closed curves such as ellipses fall back to the API call that accepts them.
- Spline and airfoil points are passed as arrays of doubles, which SolidWorks requires.
- Engraved text is built one character per text entity, because SolidWorks cannot extrude a string
  whose glyph outlines touch.

## [0.1.0] - 2026-10-11

First public release.

### Added
- 54 MCP tools covering parts, drawings and assemblies in SolidWorks: documents and exports, sketching,
  boss and cut features (extrude, revolve, sweep, loft), dress-up features (fillet, chamfer, shell, draft),
  Hole Wizard holes, patterns, mirror, reference geometry, cosmetic threads, GD&T, drawings with section
  views, materials, custom properties, equations, mass properties, geometry checks, measurement,
  screenshots, mates and interference detection.
- Entity references for faces and edges by index (`face:12`) or by a point on them (`face@50,0,-10`),
  including assembly components, with face and edge listings that describe normals, radii, axes, holes
  and bosses.
- Exact Hole Wizard placement: every hole centre is moved to the requested coordinates in the hole's
  position sketch, and positions that are not on the selected face are refused.
- STEP export read-back: the protocol is taken from the written file and an export without solid
  geometry is reported as an error. AP242 through `PublishSTEP242File2` when the MBD licence is present,
  otherwise AP214.
- Drawings inherit the model's unit system, precision and drafting standard; isometric and section views
  are placed in free space on the sheet.
- Controls for regulated work: hash-chained audit log with `solidworks-mcp verify-audit`, folder
  confinement, `--read-only`, and `--require-marking` to block exports of documents without an
  export-control marking.
- `solidworks-mcp install` for Claude Code, Claude Desktop, Codex CLI, Cursor, VS Code, Windsurf,
  Gemini CLI and opencode; `solidworks-mcp doctor` and `solidworks-mcp config`.
- Tested against SOLIDWORKS 2026 SP4 through the MCP protocol over stdio.
