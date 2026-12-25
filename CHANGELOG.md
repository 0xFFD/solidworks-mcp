# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses [Semantic Versioning](https://semver.org/).

## [Unreleased]

## [0.3.0] - 2026-12-25

### Added
- **Frames, joints, panels.** `frame_check` is a linear 3D analysis of the open weldment or of members given as points
  and sizes (reactions, deflection, twist, margins, buckling, natural frequencies). `joint_check` (bolt patterns,
  preloaded bolts, fillet welds, lugs) and `plate_check` (pressure, buckling, stress at a hole) are hand formulas with
  their sources.
- **Straight members.** `member_check` gives section properties, stresses, deflection, buckling and margins of safety
  without a Simulation licence. `section` measures the profile at a square-cut end face, `load_at` puts the load off
  the shear centre, `braced` holds the compressed side, `shear_strength` adds a shear margin.
- **Manufacture.** `dfm_check` measures sheet metal, machined, 3D printed and moulded parts against rules of thumb or
  your own `limits`, on request also wall thickness and tool reach. Findings name rule, source, measured value, limit
  and a face or edge. `ok` is true only when every rule could be applied (see `incomplete`).
- **Moulds.** `mould_split` makes core and cavity blocks, with `shrinkage`: at a plane, along a `parting_surface`, or
  with `parting='auto'` along a parting line it finds on the part; `parting.opens` says whether the halves come apart.
  `draft_check` lists undercuts, walls with too little draft and faces that the parting line crosses.
- **Contents of a tank.** `cavity_volume` gives volume, litres, centroid and mass of what a tank or housing holds up
  to a level or brim-full; `create=true` makes the liquid a body.
- **Features of imported parts.** `recognize_features` reads holes, pockets, slots and bosses with sizes and positions
  from the geometry of any part; `skipped` lists what it cannot classify. `convert_to_features` gives a whole imported
  part a feature history: SolidWorks' FeatureWorks (Professional and Premium) puts extrusions, cuts, revolves, holes,
  fillets and chamfers with dimensioned sketches in the place of the import. With `faces` it does single holes,
  fillets and pockets. Volume, size and every face are compared, and the import is put back when the shape is another
  one.
- **Direct editing.** `delete_faces` removes and heals faces (holes, pockets, fillets). `move_faces` offsets faces,
  shifts them (`translate`) or tilts them (`about`, `angle`). Both work on native and imported bodies.
- **Imports.** `import_file(replace=...)` reads a STEP, IGES or SAT file again after its new revision was saved over
  it, and puts your sketches, holes, datums and tolerances back on faces that are still in the same place; when
  something loses its place or reaches beyond the edge of its new face, the part is put back and it is named, unless
  `keep_broken=true`. `mesh_as` makes meshes solids (the default), surfaces or graphics; `mesh_units` is the unit of an
  STL.
- **Repair of imports.** `import_file(repair=true)` mends a damaged import, also one that is open already (without
  `path`): missing flat faces, bores, cones, ball-shaped faces and roundings are made again from the edges round the
  gap, loose sheets sewn, faulty faces and edges that do not meet put right. `repair` in the result compares volume,
  faces, size, faults and openings before and after, marks closings that are a guess (`sure: false`) and names what is
  left. What would make the part worse is taken back.
- **What is wrong with a body.** `check_geometry` says in words what is wrong and where (`problems`), lists surface
  bodies with their openings, and names the edges of an import whose faces do not meet (`gaps`).
- **Working with the user.** `selection` reads what the user has selected in SolidWorks, highlights things there, and
  turns pixels of the last screenshot into references. `screenshot(labels=...)` numbers faces, holes or components, and
  `screenshot(section=...)` cuts the model open for the picture, to look at walls, blind holes and fits.
- **Tubes.** `tube_route` models a bent tube, pipe, rod or harness run from corner points and bend radii, with cut
  length and bend table (XYZ and LRA, also as CSV); `action='table'` reads the table off a modelled or imported tube.
- **Extrude, revolve, sweep.** `extrude` stops at a face, plane, body or corner (`up_to`), short of it or past it
  (`offset`), starts off the sketch plane (`start_offset`) and meets chosen `bodies` only. `thin` makes walls and
  shells in `extrude` and `revolve` (open profiles too) and tubes in `sweep`. `revolve` and `sweep` take
  `merge=false`.
- **New features.** `wrap` (text and outlines engraved, embossed or scribed on curved faces), `rib`, `dome`, `helix`
  (springs, threads, spirals) and `coordinate_system`, a named frame that `mass_properties` and `export` take.
- **Patterns and planes.** `driven_pattern` follows coordinates, sketch points or a curve. `linear_pattern` and
  `circular_pattern` leave instances out (`skip`), and `circular_pattern(symmetric=true)` goes to both sides of the
  seed. `ref_plane` has the modes `normal_to_curve`, `three_points`, `tangent` and `parallel_at_point`.
- **Fillets.** `fillet` makes asymmetric (`distance2`), conic (`conic_rho`), variable (`radii`, `vertex_radii`,
  `control_points`, `transition`), face and full round fillets and setback corners (`setback`).
- **Holes.** `hole` drills several faces in one call and curved ones square to the surface, takes sizes of your own
  (`diameter`, `head_diameter`, `head_depth`, `head_angle`), and with `end='up_to_next'` goes through one wall only
  (behind a curved wall as a blind hole that is just deep enough, which `note` says). It is refused, with the reason,
  where it would stay partly closed or its tip would go into another body.
- **Editing features.** `edit_feature` changes ends, depths, radii, thicknesses, angles, counts and other sizes of
  most kinds of feature, the sketches of lofts and sweeps, what patterns and mirrors copy, body moves, flanges and
  bends, and the references of planes and axes. Values read back from SolidWorks are under `now`.
- **Bodies and surfaces.** `list_bodies`, `combine`, `move_body`, `split_body`, `delete_body`, and `body:Name`
  references for patterns and `mirror`. `surface` (ten kinds), `knit_surfaces`, `thicken`, `fill_surface`,
  `trim_surface`, `replace_face`. `surface(kind='untrim', edges=[...])` closes single holes of a surface body.
  `indent` presses one body into another, which closes round it with a clearance and a wall, or only cuts an opening
  for it. `curve` runs through points, projects a sketch or joins edges.
- **Smooth ends.** `loft` and `surface(kind='loft')` with `start` or `end` set to `'tangent'`, and
  `fill_surface(continuity='tangent')`, go on from their neighbours without a crease and return the angle left.
- **Sketch editing.** `list_sketch` lists segments and points; `modify_sketch` trims, extends, splits, offsets,
  converts, mirrors, moves, rotates, patterns and deletes them, and adds fillets, relations, driving dimensions,
  blocks, spline points and pictures to trace. Relations and dimensions can be deleted (`rel:N`, `dim:D1`).
- **Sketch checks.** `list_sketch(check=true)` says whether a sketch does for extrude and revolve and what is wrong
  where; `relations=true` lists relations and dimensions. After an edit `finish_sketch` gives volume and
  `rebuild_errors`.
- **3D sketches.** `start_sketch(on='3d')` takes lines, polylines with bend radii, arcs, splines and points in model
  coordinates; `modify_sketch` adds relations (`along_x`, `along_y`, `along_z`) and true-length dimensions.
- **DXF outlines.** The `sketch` entity `dxf` draws outlines from an ASCII DXF file, chosen by layer, scaled, turned
  and mirrored, and reports size, open ends and what it left out. A file that does not say its unit is refused.
- **More sketch entities.** Curves from equations, NACA 5-digit airfoils and ones from coordinate files
  (`te_thickness`), arc slots, slots by overall length, polygons by `across_flats`, rectangles by `center`,
  `width` and `height` or with corner `radius`, and text with `font`, `bold` and round an `arc`.
- **Sheet metal.** `sheet_metal_base`, `edge_flange`, `miter_flange` (also with a `lip`), `hem`, `jog`,
  `sketched_bend`, `closed_corner`, `convert_to_sheet_metal`, `forming_tool` and `create_forming_tool` (from a
  modelled punch), and `flat_pattern` for the blank size, flattening and DXF or DWG export with bend lines.
- **Flanges and corners.** `edge_flange` covers part of an edge (`width`, `between`, `relief`) and follows arcs that
  bulge outward. `miter_flange(profile=...)` takes any straight lines, `lofted_bend` makes transitions that flatten,
  and `closed_corner` breaks corners (`break_radius`, `break_chamfer`) and makes round, square and slotted reliefs
  (`relief_diameter`, `relief_square`, `relief_slot`).
- **Gussets and cross breaks.** `sheet_metal_gusset` presses ribs with a round or flat back into a bend and checks
  that the part still flattens. `cross_break` creases flat panels from corner to corner; `flat_pattern` lists the
  breaks and writes their lines into the DXF.
- **Bend values.** `bend_deduction` and `bend_allowance` as alternatives to `k_factor`, for a sheet or for single
  flanges, jogs and bends. `gauge_table` reads SolidWorks .xlsx gauge tables without Excel;
  `sheet_metal_base(gauge=...)` takes thickness and radius from one, `edge_flange(gauge_table=...)` the bend value.
- **Blanks.** `flat_pattern(bend_schedule=true)` lists every bend for the press brake; `action='unfold'` and `'fold'`
  allow cuts across bends. `extrude(cut=true, normal_to_sheet=true)` cuts square to an inclined sheet.
- **Weldments.** `structural_member` builds tubes, bars, angles and channels along sketch lines without the profile
  library, placed by `angle`, `mirror`, `align_to`, `locate` and `gap`. The result names the size it took from a profile
  file with several (`profile_config`). `end_cap` and `gusset` add plates.
  `trim_members` joins corners and T-joints, cuts to slanted walls and copes round tubes, with a cutting `template`. A
  call that fails leaves every member, feature and name as it was.
- **Weld beads.** `weld_bead` lays fillet weld beads between two bodies of a part or along edges: one side, both sides
  or all around, part of a joint, intermittent and staggered. It gives the length and mass of the weld metal for each
  size, `cut_list` lists the same under `welds`, and `drawing_table(kind='weld')` inserts the weld table.
- **Cut lists.** `cut_list` gives quantities, cut lengths, end angles, plate sizes, material and mass, a saw plan for
  bars of `stock_length`, and CSV files. Members and plates describe themselves ('SQUARE TUBE 40 X 40 X 3').
- **Mates.** `add_mate` makes limit, width, symmetric, gear, slot, hinge, rack and pinion, screw, universal joint, cam
  and path mates. A path mate keeps a vertex on an edge or a chain of sketch curves; `path_orientation` `'tangent'` or
  `'two_point'` turns the component with the path (`forward`, `up`, `reverse`).
- **Components.** `list_mates` lists mates with values, limits and errors, what can still move, and in `within_limits`
  the parts that limit mates may let travel, which SolidWorks calls fully constrained. `edit_component` moves, turns,
  fixes, hides, reconfigures and replaces components. `insert_component` takes `configuration`,
  `rotation` and `positions`. `subassembly` forms, dissolves and saves out sub-assemblies.
- **Exploded views.** `exploded_view` steps run along the axes, an edge or axis, square to a face, or radially; the
  result gives the measured travel and turn. `add_view` and `edit_view` show them on drawings (`exploded=true`).
- **References.** `vertex@x,y,z`, nested components (`face@Sub-1/Bolt-2/x,y,z`), and planes, axes, points and sketches
  of a component (`plane:Bracket-1/Top`, `axis:Kit-1/Pin-2/Axis1`, `point:Bracket-1/Origin`).
- **Clearance and mass.** `interference_check(minimum_clearance=...)` reports components that come too close, with the
  nearest points. `mass_properties` weighs chosen `components` or `bodies`, adds inertia `about` a point or in a
  `coordinate_system`, principal axes and the share of each component (`by_component`).
- **Mechanisms.** `motion_range` takes a mechanism through its travel by a mate, or by turning or pushing a component,
  and gives exact positions, ratios, clearances, overlaps, where the travel ends (`blocked_at`) and where a part
  jumps. A component that does not come back is named. A limit angle leads from 0 deg up only; a limit mate that
  others stop part way ends the travel there, and one that cannot move its parts says what holds them. `motion_study`
  runs motors in Basic Motion, at constant speed or with `move`, `oscillate`, `table` or `formula`, and shows how
  parts fall, swing, land on each other and settle with `gravity`, `contacts` and `springs`.
- **Tolerance stacks.** `tolerance_stack` gives worst case and RSS for 1D to 3D stacks with GD&T zones, from model
  dimensions or numbers. `expression` takes a formula and adds a Monte Carlo run, `result` measures the gap in the
  model with its dimensions at their limits, and `lower` and `upper` give limits on one side of nominal.
- **New drawings.** `create_drawing` picks the largest standard scale that leaves room, puts border and title block on
  the sheet (`sheet_format`), and takes `center_marks` and `configuration`. `sheets` adds sheets.
- **Views.** `detail_view`, `projected_view`, `auxiliary_view`, `broken_view`, `breakout_section` and `add_view`.
  `section_view` cuts along `points`, leaves components whole (`exclude`, `exclude_fasteners`) and limits its `depth`.
  `edit_view` moves, rescales, restyles, crops and deletes views and adds centre marks, centrelines and alternate
  positions.
- **Dimensions in drawings.** `drawing_dimension` measures between edges, faces and vertices, and makes hole callouts
  for any cut and ordinate rows (`kind`). `view_dimensions` lists, moves and arranges dimensions and sets decimals,
  `text` such as 4X or TYP, tolerances and fits, also of single sizes in a hole callout (`of`). ISO fits are checked,
  with their limits in `fit_limits_mm`. A hole reads its depth or THRU from whichever edge or face it is called out,
  also with chamfers, steps, a groove or a relief inside, where SolidWorks writes something else; counterbores and
  bearing seats made with cuts have the depth or THRU of each bore. Added text leaves the sizes in a callout, and is
  drawn on as many lines as it has.
- **Tables in drawings.** `drawing_table` makes parts lists with balloons (`bom_type`), revision blocks that take
  further rows and symbols, hole, general, dash-number and cut list tables, and bend tables (`kind='bend'`).
- **Weld symbols, notes and a check of the sheet.** `add_weld_symbol` (ISO 2553 or AWS); `add_note` with a leader
  (`view`, `attach`) or as a `flag`; `drawing_check` finds what a checker would mark, and what mends it: annotations
  without their feature, overlaps, crossing leaders, dimension lines on top of each other, missing or doubled
  dimensions, fits in hole callouts with the limits of another size, empty title block fields.
- **GD&T.** Composite frames, projected zones, all-around, all-over (SOLIDWORKS 2026 SP2), between and `unequal`
  profiles, and datum targets (`add_datum_target`, also on the `far_side`), on assembly components too. `dimxpert`
  applies an automatic scheme with your `values`, changes single tolerances, also of sizes that share one text and with
  both limits on one side (`upper`, `lower`), lists the `spacing` within hole patterns and writes an inspection list
  (`action='export_list'`). `annotation_views` makes and names views.
- **DimXpert piece by piece.** `dimxpert(action='add')` puts single datums, sizes, locations, angles, basic dimensions
  and geometric tolerances (eight kinds, with diameter zone, MMC or LMC and composite frames) on the faces you name,
  all of a call or none. One of several equal holes stands for their pattern, or with `alone` for itself. `remove`
  takes single ones off. `import_scheme` takes over the scheme of another configuration or of a copy of the part, and
  `general` gives what has no limits of its own the general tolerances of ISO 2768-1.
- **Tolerances on the model.** `set_dimensions(tolerances=...)` puts tolerances and fits on model dimensions.
- **Configurations.** `configurations` manages them, `set_dimensions` and `feature_action` change only those named,
  and `configuration_table` builds dash numbers from rows. `from_file` applies an .xlsx or .csv table in the layout of
  a SolidWorks design table, `compare=true` lists the differences, `save_as` writes the table. No Excel is needed.
- **Equations and materials.** `equations(set={name: expression})` changes, adds or deletes one by name, and missing
  variables are flagged. `list_materials` finds everyday names such as 'carbon fibre'.
- **Releases.** `release` issues a part or assembly and its drawing at a revision without PDM: checks, revision stamp
  and row, issue files (`flat_dxf` and `eprt` too) and native copies in `releases/<part number>/<revision>/`, logged
  with SHA-256 checksums. `dry_run=true` lists what stands in the way; `after` confirms a new revision scheme.
- **Releasing assemblies.** `components='check'` wants every file as released, `'pack'` issues a set that opens by
  itself, `'release'` first releases new and changed parts (`component_revisions`, `standard_parts`).
- **What was released.** `release_status` and `solidworks-mcp verify-release` compare issued files with the log and
  the manifests; `release_status(where_used=...)` lists the files and released assemblies that use a file.
- **Exports.** `export(mesh=...)` sets how fine STL and 3MF files are and where they lie; `coordinate_system` writes
  model files in a frame of the model; `pmi_warning` names tolerances that a STEP file lacks, `pmi` says whether an
  eDrawings file has them (`hidden` when all are hidden in the model), and `pmi_parts` names parts whose tolerances an
  `.easm` lacks.
- **Export-control markings.** A drawing takes its model's marking, and sheets that do not show it are flagged, or
  refused under `--require-marking`. Exports name components that are marked differently.
- **Session.** When SolidWorks stops at a message box, the agent is told what it says. `memory_warning` tells when
  Windows is nearly out of memory. `verify-audit --expect-seq N --expect-hash HASH` finds records cut off the end of
  the audit log. `design_guide` has the topics `sheet_metal` and `tools`.

### Changed
- **Speed.** Tool calls are much faster: SolidWorks no longer does its idle work after every single API call.
- **Unknown names are refused** instead of dropped: parameters, and keys in `sketch` entities and `modify_sketch`
  operations, with the nearest name that exists; keys in explode steps, motors and stack contributors, with the ones
  they take. Before, the tool ran with its defaults (`close_document(save_changes=true)` closed without saving).
- **Input that had no effect or contradicts itself is refused**, with what to give instead: `depth2` with midplane,
  `count2` without `direction2`, helix values that disagree, a circle's radius and diameter that disagree, fillet
  parameters of another kind, points off the sketch plane, hole and shaft classes without a fit type, a distance or
  angle mate without its value, an open `sheet_metal_base` profile without `depth`, and more.
- **Ambiguous picks.** `face@x,y,z` and `edge@x,y,z` are refused where several faces or edges meet, with the indices
  to choose from; the first one found was used before.
- **Existing files.** `save_document`, `import_file`, `create_drawing`, `create_forming_tool` and saved sketch blocks
  replace a file only with `overwrite=true`, like the new `configuration_table(save_as=...)` and inspection lists.
  Exports, pictures and other tables still replace theirs and say `replaced`; the older file stays when the new one
  fails. `configuration_table(export_csv=...)` leaves a file alone that holds notes or values the model does not have.
- **Folders.** Only `release` writes in the releases folder. Templates must lie in an allowed folder or in a template
  folder set in SolidWorks.
- **Read-only mode** goes by the call: tools such as `equations` and `sheets` can list, documents open with
  `read_only=true`, and `release(dry_run=true)` works. `cut_list` and `screenshot(save_as=...)` are refused there now.
- **Audit log.** Calls with parameters that do not fit and calls of unknown tools are logged too, and a call that
  cannot be recorded is not made. `verify-audit` also looks for the records noted in release manifests.
- **Verdicts of `member_check`.** Sideways, wall and torsional buckling, twist, and bending that grows under
  compression count now. Margins of open, thin and compressed members can be lower, `ok` can turn false, and it is
  null where something could not be checked.
- **Mates.** `add_mate` refuses a mate that over-defines the assembly or cannot be solved, and leaves the assembly as
  it was. Broken mates now count as rebuild errors in `list_features`, `rebuild` and `set_dimensions`.
- **Clashes inside sub-assemblies** are found by `interference_check`; `treat_subassemblies_as_components=true` gives
  the old behaviour. Clashes marked as ignored in SolidWorks are listed under `ignored`.
- **Parts lists.** `bom` has a line for each `configuration`, with its own mass and properties. `top_level_only=false`
  lists parts only, so nothing counts twice. `excluded` and `file_missing` name what is left out.
- **Measuring.** `distance_mm` of `measure` is the clearance between holes and shafts, no longer the distance of their
  centres (`center_distance_mm`). `bounding_box` leaves out envelopes and hidden parts and names them
  (`envelopes_left_out`, `hidden_left_out`). `mass_properties` gives products of inertia as tensor elements whatever
  the document option says, so signs can differ.
- **Body checks.** `check_geometry` looks at surface bodies too: `ok` is false when one of them is faulty, and for an
  import that came in only as open surfaces.
- **Components.** `list_components` says `file_missing` instead of `suppressed` for a missing file, and adds
  `configuration`, `rotation_deg`, `constrained`, `hidden` and `lightweight`. `open_document` loads the parts of an
  assembly fully, whatever your option for lightweight loading says.
- **Sheet metal.** `flat_pattern` gives values under `bodies` for a part with several sheets, and one DXF for each
  (`exported.files`). Gauge tables that do not say their unit are refused. `cut_list` counts plates apart from
  `members`.
- **Patterns.** `driven_pattern` counts the seed in `instances` (4 points give 5) and works out `spacing` along a
  curve itself; a feature that another curve pattern copies already is refused, because it can hang SolidWorks.
  Circular sketch patterns over part of a circle run counterclockwise; a negative angle gives the old direction.
  A curve with sharp corners is refused with what to do instead, as SolidWorks does not follow one.
- **Fillets.** `radii` or `vertex_radii` alone make a variable fillet, `faces2` a face fillet. Setback fillets also
  round the edges that run on tangentially (`edges_used`), unless `tangent_propagation=false`. A variable fillet wider
  than a flat face beside its edge says so, as a constant one does.
- **Edits.** `edit_feature` lists later features that a change breaks (`broken_later`) and checks that most kinds of
  change took effect. `move_faces` checks where the faces ended up and otherwise removes the feature.
- **Views.** New sections, details and auxiliary views take the next letter free on all sheets. Sections and
  break-outs that cut nothing are refused instead of staying. A4 with an ISO, DIN, JIS, BSI or GB format needs `A4V`.
- **Arranging.** `view_dimensions(arrange=true)` moves only labels of its own view, and only those that overlap
  something or whose leader crosses a line; the others stay where you put them. `crossings` names what still crosses,
  `no_room` the texts without a free place. Dimensions go to the opposite side of a view when one side is full, and
  diameters and frames beside it stand in the order of their holes.
- **Tolerances.** `add_geometric_tolerance` refuses frames that neither ASME Y14.5 nor ISO 1101 has: orientation,
  runout, concentricity and symmetry without a datum, a diameter or projected zone or a material condition where none
  can be. A tolerance set by `view_dimensions` gets the decimals it needs on the sheet (`tolerance_decimals`).
- **Exports.** An exploded assembly goes into model files as assembled. `export` and `save_document` warn of sheet
  metal shown flat, and `release` refuses it. `export` names envelopes that go into the file and hidden components and
  bodies that do not (a part's Parasolid file has them). STL files are in mm whatever your SolidWorks option says. SAT
  files, and IGES files made of NURBS surfaces, come in with planes, cylinders and cones instead of free-form faces.
- **Under `--require-marking`** pictures of a drawing, tables written as files and the native files of a release need
  a marking too. A configuration's own marking goes before the file's.
- **What a release issues.** `release` takes the configuration that the drawing shows instead of the active one, and
  files a dash number under its own PartNo. Issued files are read-only. Rebuild errors inside the parts of an
  assembly, missing files and a release log that another program has rewritten are refused.
- **Configuration tables.** `configuration_table` without rows gives the values that differ between configurations,
  not only names. Its files and tabulated drawing tables leave out flat pattern and SpeedPak configurations.
- **Approval.** `configurations` carries the destructive hint, so clients can ask before it runs.

### Fixed
- **Starting SolidWorks.** A SolidWorks started by the server could stop with 'Failed to load Microsoft .NET
  Framework.', because MCP clients start servers without `windir`; the server sets it now. Options without a command
  (`solidworks-mcp --read-only`) start the server.
- **SolidWorks in other languages.** Views, sketch origins, table columns and cut list properties were looked up by
  English names, so `add_view` failed and `create_drawing` left out the isometric view (#1).
- **Mapped drives.** Drawings and assemblies did not find a model that was opened through a mapped drive or a junction.
- **Wrong document.** Files of the same name in other folders or with another extension could be taken for each other,
  and a document that could not be activated went unnoticed. Imports could share their title with an open part.
- **Audit log.** Several clients on one workspace broke the chain, because each server went on from its own last
  record; they take turns now. A line cut short by a crash no longer makes the log unusable.
- **Network shares** outside the allowed folders are refused without contacting the server, which could have got the
  user's credentials.
- **Errors.** A failure that SolidWorks survives is told apart from a crash, and a busy SolidWorks from a closed one.
- **Installing.** `solidworks-mcp install` keeps what you added to the server's entry, no longer drops other servers
  from a split Codex configuration, and leaves invalid files alone.
- **Rebuilds.** A changed dimension, equation or tolerance could leave the geometry as it was, because SolidWorks can
  report a rebuild as done and still need one; every rebuild checks now.
- **Failed calls clean up.** Refused fillets, knits, trims, moves, patterns, sections, tables and frames left
  something behind, so the corrected call met another model. `sketch` and `set_dimensions` are all or nothing. When a
  sketch failed, the next feature silently took an older one.
- **Rounded polylines** refused corner radii that fit (#2, #3); two corners share the side between them, also in 3D.
- **Sketch shapes.** Rectangles turned into squares while Shift was held, polygons came out in the wrong size,
  mirrored hole grids and airfoils were wrong, arcs with rounded ends were not drawn, and an arc given as 'clockwise'
  ran the other way. Text is spaced from its outlines, and a font that is not installed is refused. An outline with a
  centre line through it no longer counts as two `closed_regions`.
- **Sketch editing.** The sketches of a wizard hole went by the name of another sketch, with its dimensions. Chamfers
  damaged the corner, circular patterns turned about another point, moves in 3D sketches ignored coordinates, and a
  conflicting relation stayed or cost an older one. Over-defining dimensions could open a dialog that blocked the
  server. `delete` could reach features outside the sketch. `insert_block` placed old versions of changed files, and
  copies of a block with slanted lines came out turned to one of its lines.
- **Holes.** `fit` was ignored for plain holes, and 'Ø4' or 'Ø5' could drill 0.4 or 47 mm; a hole is kept only in the
  size asked for (`diameter_mm`). Through holes keep `thread_depth`, `edit_feature` keeps the fit, and
  `cosmetic_thread=false` leaves the thread out.
- **Features.** `edit_feature` changed nothing for a depth on a through-all cut or an angle on a two-distance chamfer.
  A negative plane offset was taken as 0, and `move_body` lost the shift when it also turned. `fillet` warns when a
  radius swallows the face beside it, and takes the start of an edge from its start vertex.
- **Sizes of holes.** For a hole that ends at a face a new size from `edit_feature(size=...)` was accepted and the hole
  stayed as it was; a blind tapped hole took the depths of the new size from the table (M6, 12 mm deep, became M10,
  27.5 mm deep) without a word. It keeps its depths now, and a hole that no longer comes out gets a `warning`.
- **Imports and direct editing.** `delete_faces` needed every face of a counterbore, or took the hole in the other lug
  too; `move_faces` opened half of a split bore and could not offset a split cone. STL and 3MF files came in without mass.
- **Surfaces and moulds.** `trim_surface` refused trims where the point to keep lies in the bounding boxes of both
  pieces, and could keep the wrong one of a window and the rest. A tool that does not reach the surface is refused
  before SolidWorks stops at a message box, and one that ends inside it is told. Surfaces knitted from several faces
  are trimmed as well. `fill_surface(knit=true)` failed on a skin that is still open and took in surfaces the patch
  does not meet. Shrinkage moved the base off the parting plane. `knit_surfaces` closed every gap up to 0.1 mm,
  whatever `tolerance` said.
- **Sheet metal.** `edge_flange` reported flanges without material and made faulty bodies on edges that meet; `jog`
  failed on short landings; `forming_tool` ignored `flip`. `flat_pattern` gave too large a blank for tilted sheets and
  left out all but the first body. A second `sheet_metal_base` changed the first sheet, and one made after the first was
  deleted got its bend radius. `edge_flange` failed on edges of two sheets in one call. `sketched_bend` and `jog` bent
  with K-factor 0.5 instead of the sheet's, `midplane` and the `reverse` of `hem` did nothing, and
  `convert_to_sheet_metal` missed walls in sound trays.
- **Gauge tables** by bend angle or in inches were misread; fractions (7/64) are read now, and gauges that cannot be
  read are refused or listed (`unread`).
- **Weldments.** `cut_list` gave lengths in the document's unit as mm. `end_cap` capped walls with holes in them.
  `structural_member` could delete your own profiles; generated ones are in `profiles/generated` now.
- **Assemblies.** `insert_component` left a window open for each part, `feature_action` did nothing on components,
  `add_mate` dropped `alignment` for hinge, slot and screw mates, and path mates misplaced chains of curves that were
  not on the Front plane. A slot mate at 25 percent put the pin at 0.25 percent.
- **Undo.** `undo` reported steps that SolidWorks had not taken back, such as mates, components and what is drawn in an
  open sketch. It names what went and what came back now, or says that nothing did.
- **Motion.** `motion_study` lost whole turns and read 270 degrees as 90 the other way, and nothing moved with limit
  mates; they are off during the study now, and passed limits are named. Later mates could go into the study.
- **Tolerance stacks.** With numbers only, `tolerance_stack` no longer needs SolidWorks. The worst case of a formula
  could be missed, model angles were read as mm, and symmetric tolerances counted on one side.
- **Checks.** Masses, parts lists and body checks could miss hidden or lightweight items or cover only what was
  selected. `bounding_box` was too large on curved parts. `list_edges` could give points beside the edge,
  or the end of an arc as its middle.
- **Placing in drawings.** Views, tables, balloons and annotations could land on each other, on the title block or
  outside the border; they go to free space now, and a warning says what does not fit. Model dimensions, datums and
  frames are shown once, not in every view.
- **Views.** `section_view` cut beside the part, `create_drawing` ignored a set scale, `projection='first'` did not
  reach later views, `auxiliary_view` ignored `position`, and `broken_view` reported breaks that were not made;
  it says now which break is in the way. `breakout_section` accepted one that cut nothing.
- **Drawing contents.** Dimensions, callouts and threads were missing in some sessions, and tolerances on Hole Wizard
  callouts did not reach the sheet. In `view_dimensions` a mistyped fit class was accepted, a class that SolidWorks has
  no limits for was printed with 0/0, `min` and `max` did not work, and refused changes stayed half done.
- **Tables in drawings.** BOM and title block show the part number property instead of the file name. Tabulated tables
  are in the drawing's unit and take the model of `view`. Unknown revision fields are refused. A parts list from a
  template with a hidden column could lose its file names although the parts had no part number.
- **GD&T.** `dimxpert` listed old limits for dimensions with a general tolerance, and the inspection list wrote a
  material condition on a datum twice. On inch parts frames held mm numbers (0.254 mm read 0.254 in), and `dimxpert`
  gave tolerances and some angles 25.4 times too large; it also deleted the old scheme before it had checked the datum
  faces. A frame with a datum not on the model came out empty, wrong modifiers were dropped, datum letters could be
  used twice, and drawings lost one of two equal frames. `document_settings` warns that the numbers in frames stay
  when the length unit changes.
- **Exports.** Assemblies failed to export to STL, STEP files could hold wireframe or lack components without a word,
  and exports changed your SolidWorks options. `open_document` and `export` name missing files.
- **Closing.** `close_document` reported changes as discarded although an open assembly kept the part loaded. A document
  opened through a mapped drive or a junction was not found by its path.
- **Releases.** A release that failed left the revision stamped, and a retry added a second row; it is taken back now.
  The first view's model was released whatever was active, and B after A1 was refused. In a revision block with columns
  of your own the description or the name of the approver could go under the wrong one; what could be under several is
  left empty now, and told.
- **Properties and equations.** Date, Number and Yes/No properties could end up empty. `equations` flagged SW-Mass and
  custom properties as missing; it names the unit of its values. `set_dimensions` took pattern counts as mm, and
  `set_material` a `database` that does not exist.
- **Configurations.** `configuration_table` changed the active configuration and showed 0 for a dimension without a
  value in a configuration. `feature_action(action='unsuppress')` brings back only what is named and lists the rest in
  `still_suppressed`.
- **Pictures.** `screenshot` cut off sheets and dark parts, and framed parts away from the origin off centre.
- **Design guide.** The avionics tray bends 6061-T6 at a safe radius; the stretched-X frame is longer than wide.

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
