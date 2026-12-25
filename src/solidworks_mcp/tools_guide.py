"""Design knowledge for agents: workflows, worked recipes and engineering rules of thumb.

An agent asked to "build an interceptor drone frame" usually knows the words but not the numbers or
the order of SolidWorks operations that produce a sound part. design_guide gives it both. The values are
general guidance for preliminary design; the agent is told to state its assumptions and an engineer
reviews the result.
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field

from .registry import READ_ONLY, tool

GUIDES: dict[str, str] = {}

GUIDES["workflow"] = """\
WORKFLOW FOR ANY DESIGN REQUEST
1. Pin down the requirements before modelling. If the request is short ("build an interceptor drone
   frame"), choose sensible values from these guides, state them as assumptions in your reply, and
   record them in custom_properties (Description, plus any key figures).
2. Plan the parts: list each part, its material, the manufacturing process (CNC plate, machined
   block, composite plate, additive) and how parts join (fasteners, standoffs, bonding).
3. Model each part as its own .sldprt in a clean feature order:
   base sketch -> extrude/revolve -> secondary bosses -> cuts and holes -> patterns/mirrors ->
   fillets and chamfers last. Keep the part symmetric about the default planes where the design is.
4. After every feature read the result: a missing feature, a rebuild error or an unexpected
   volume_mm3 means something went wrong; fix it (undo, set_dimensions) before continuing.
   Take a screenshot after each major step and look at it.
5. Engineering data: set_material, custom_properties (PartNo, Description, Revision, Material,
   ExportControl marking when required), document_settings(drafting_standard='asme' or 'iso').
6. Verify: check_geometry (must be ok), mass_properties (mass and centre of mass against the
   budget), bounding_box (envelope), measure for critical clearances.
7. Assemble: new assembly, insert the base part with fix=true, add the others (insert_component
   takes positions=[...] for several instances, a rotation and a configuration), mate them
   (concentric for holes and pins, coincident for faces, or for planes and axes of the parts:
   'plane:Bracket-1/Right', 'axis:Bracket-1/Axis1'). list_mates shows what each mate holds, and in
   can_move what is still free. Then interference_check (must be 0; minimum_clearance=... for what
   has to keep its distance) and bom() for the parts list and mass budget. edit_component moves,
   turns, swaps or hides what is already there.
8. Output: save_document every part and the assembly, export STEP for suppliers, create_drawing
   for parts that get manufactured, add datums and GD&T on functional faces first.
9. Report: what you built, the assumptions, mass and CoG, files written, and anything an engineer
   must check (strength, vibration, thermal, fasteners).

COORDINATES
- Units are mm and degrees. Model axes: X right, Y up, Z towards the viewer (Front view).
- The Top plane is XZ: a sketch on it uses sketch +X = model +X and sketch +Y = model -Z, and an
  extrude from it goes +Y. Use coords='model' in sketch() to avoid converting by hand.
- The Front plane is XY (extrudes go +Z); the Right plane is YZ (extrudes go +X).
- For flat parts (frame plates, brackets) sketch on the Top plane and extrude up in Y.

SKETCH TECHNIQUE
- One closed outline per region. Overlapping closed shapes in one sketch create ambiguous regions:
  build overlapping shapes as separate features (each extrude merges with the body) instead.
- polyline with radius draws any rounded outline in one entity (plates, arms, brackets).
- bolt_circle and circle_grid place hole patterns; mirror:'both' makes symmetric copies.
- Cutting features: put all holes of one depth in one sketch and do one extrude(cut=True).
- Prefer hole() for standard fastener holes (counterbore, countersink, tapped): exact positions and
  correct callouts on drawings. Plain circles cut through are fine for clearance holes in plates.
"""

GUIDES["multirotor"] = """\
MULTIROTOR FRAMES (quad, hex, octo; racing, cinematic, interceptor and other high-speed types)

SIZING
- Wheelbase W = diagonal distance between opposite motor centres. For an X quad the motors sit at
  (+-W/2*cos45, +-W/2*sin45) about the centre, so adjacent motors are W/sqrt(2) apart.
- Propeller clearance: W/sqrt(2) >= prop diameter + 6..10 mm. Prop diameters: 3 in = 76.2 mm,
  5 in = 127 mm, 7 in = 177.8 mm, 10 in = 254 mm.
- Propeller disc clearance in plan view: every part of the frame and payload that is not under the
  motor's own arm must stay at least prop radius + 5 mm from that motor's centre. Check the corners of
  the centre plates and of any fairing: they are the usual offenders on stretched-X frames.
- Typical wheelbases: 3 in props ~ 120-150 mm, 5 in ~ 210-240 mm, 7 in ~ 280-330 mm,
  10 in ~ 400-450 mm.
- Stretched-X (longer front-back than side-side) suits fast forward flight and gives room for a
  forward sensor; keep the thrust centre at the centre of mass.

MOUNTING PATTERNS (check the actual component datasheet)
- Flight controller / ESC stacks: 30.5 x 30.5 mm M3, 20 x 20 mm M2 or M3, 25.5 x 25.5 mm M2.
  As bolt_circle: pcd = side * 1.4142 (30.5 -> 43.13, 20 -> 28.28, 25.5 -> 36.06), start_angle 45.
- Motors, common bases: 12 x 12 mm M2 (13xx-15xx), 16 x 16 mm M3 (22xx-24xx),
  19 x 19 mm M3 (25xx-28xx), 25 x 25 mm M3 (larger). As bolt_circle pcd 16.97 / 22.63 / 26.87 / 35.36.
  Add a centre clearance hole for the shaft and circlip, typically 6-9 mm.
- Camera mounts: 19 mm (micro) and 20-22 mm wide cages are common; a forward camera on a fast frame
  is tilted up 30-60 degrees.

STRUCTURE
- Carbon fibre plate (material 'CFRP plate quasi-isotropic (generic)'): arms 4-6 mm thick for
  5-7 in craft, bottom plate 2-3 mm, top plate 1.5-2 mm. Unibody (arms and centre in one plate)
  is stiffer; separate arms are replaceable.
- Arm width at the root 12-16 mm (5 in) to 18-25 mm (7-10 in); taper towards the motor; round the
  motor pad to the motor diameter plus 2-4 mm.
- Arm stiffness check (cantilever): tip deflection d = F * L^3 / (3 * E * I), I = b * t^3 / 12,
  with F = maximum thrust per motor (N), L = arm length (mm), b = width, t = thickness, E for CFRP
  plate about 50 GPa (50000 N/mm^2). Aim for d below about 1 % of L.
- Standoffs between plates: M3 aluminium, 20-35 mm tall; give the stack and wiring 2-3 mm clearance.
- Inner corners need radii (CNC routing, stress): at least 1.5 mm, more at arm roots (3-8 mm).
- Lightening cut-outs: keep at least 3 x hole diameter of material around fastener holes and at
  least 4 mm webs in 3-5 mm carbon plate; never cut through the arm root.
- Interceptor and other high-speed airframes: aim for thrust-to-weight above 4:1, small frontal
  area, a canopy or fairing over the stack, a stiff stretched-X frame, a forward sensor or camera
  mount with clear field of view past the props, and mass concentrated near the centre. Model
  the fairing as a separate part (loft between ellipses on offset planes, then shell 1.2-2 mm for
  PA12 or PETG). Keep payload, release or effector design out of the frame model unless the
  requirement explicitly specifies an approved interface.

RECIPE: STRETCHED-X QUAD FRAME, 5 IN PROPS (verified end to end with this server; adapt the numbers)
Layout on the Top plane: sketch +Y is forward (model -Z). Motors at (+-75, +-100): side spacing 150 mm,
fore-aft 200 mm, both above 127 + 10. Body 60 x 96 mm (corners at (+-30, +-48)): nearest body corner is
69 mm from each motor, clear of the 63.5 mm prop radius by 5.3 mm. The arms leave the body over its corners.
Standoffs on the centrelines, away from the arm roots and the stack: (+-21, 0) and (0, +-39).
BOTTOM PLATE (5 mm CFRP)
  new_document(kind='part'); document_settings(drafting_standard='iso')
  start_sketch('plane:Top'); sketch([{type:'rounded_rectangle', corner1:[-30,-48], corner2:[30,48], radius:8}])
  finish_sketch(fully_define=true); extrude(depth=5)                                    # body
  start_sketch('plane:Top'); sketch([{type:'slot', start:[12,27.2], end:[75,100], width:14, mirror:'both'}])
  finish_sketch(); extrude(depth=5)                                                    # four arms, merged
  start_sketch('plane:Top'); sketch([{type:'circle', center:[75,100], diameter:30, mirror:'both'}])
  finish_sketch(); extrude(depth=5)                                                    # motor pads
  list_edges(type='line'); fillet(radius=5, edges=[the eight 5 mm tall edges where arms meet the body: near
     (+-20.7, +-48) and (+-30, +-37.3) in the sketch])
  start_sketch('plane:Top'); sketch([
     {type:'bolt_circle', center:[75,100], pcd:22.63, count:4, hole_diameter:3.4, start_angle:45, mirror:'both'},
     {type:'circle', center:[75,100], diameter:7, mirror:'both'},                      # motor shaft
     {type:'bolt_circle', center:[0,0], pcd:43.13, count:4, hole_diameter:3.4, start_angle:45},  # 30.5 stack
     {type:'circle', center:[21,0], diameter:3.4, mirror:'left_right'},                # standoffs
     {type:'circle', center:[0,39], diameter:3.4, mirror:'up_down'},
     {type:'slot', start:[-5,27], end:[5,27], width:8, mirror:'up_down'},              # body lightening
     {type:'slot', start:[40.2,59.8], end:[52.4,73.9], width:5, mirror:'both'}])      # arm lightening
  finish_sketch(); extrude(cut=true, end='through_all_both')
  start_sketch('face@10,5,0'); sketch([{type:'text', at:[-14,-10], text:'INT-FRM-001', height:3.5}])
  finish_sketch(); extrude(cut=true, depth=0.3)                                        # part marking
  set_material('CFRP plate quasi-isotropic (generic)'); custom_properties({PartNo, Description, Revision})
  check_geometry(); mass_properties(); screenshot(view='top'); save_document('drone/frame_bottom.sldprt')
TOP PLATE (2 mm CFRP): same body outline extruded 2 mm; the same stack holes, standoff holes and
  body slots cut through_all_both. STANDOFF: polygon sides 6 radius 3.175 (to the
  corners; 5.5 mm across flats = radius x 1.732) extruded 25,
  hole(size='M3', kind='tapped', depth=7, thread_depth=6) at [0,25,0] and at [0,0,0], material 6061-T6.
FAIRING (PA12): ref_plane offset from 'plane:Front' 45 and 95 with flip=true (forward), ellipses with
  radius_x x radius_y 27x20, 25x19 (center [0,2]) and 9x7 (center [0,4]) on Front, Plane1, Plane2, loft(profiles=[all three]),
  shell(thickness=1.5, remove_faces=['face@0,0,0']).
ASSEMBLY
  new_document(kind='assembly'); insert_component('drone/frame_bottom.sldprt', fix=true)
  insert_component positions put the component ORIGIN at the point, in assembly mm.
  insert_component('drone/standoff_25.sldprt', positions=[[21,5,0], [-21,5,0], [0,5,39], [0,5,-39]])   # all four
  For each standoff at (x, z) = (+-21, 0) and (0, +-39) in model coordinates (sketch y 39 is model z -39):
    list_faces(component='standoff_25-N', type='cylinder')
    add_mate('concentric', [standoff hole face 'face:standoff_25-N/<i>', 'face@frame_bottom-1/<x+1.7>,2.5,<z>'])
    add_mate('coincident', ['plane:standoff_25-N/Top', 'face@frame_bottom-1/<x>,5,<z+3.5>'])   # its base is on its Top plane
  insert_component('drone/frame_top.sldprt', position=[0,30,0]); coincident its bottom face to a standoff top,
    concentric two of its standoff holes with the bottom plate's.
  insert_component('drone/fairing.sldprt', position=[0,52,40], fix=true)
  list_mates() must have no in_error; can_move still names the standoffs, which may turn about their own axes.
  Propellers: a flat disc of the propeller's diameter as a part, inserted at the four motors with positions=[...];
    interference_check(minimum_clearance=5, components=['prop_disc-1', 'prop_disc-2', 'fairing-1']) measures between them.
  interference_check() must report 0; mass_properties() gives the frame mass and centre of mass
    (by_component=true: what weighs how much and where, to balance it by moving the battery or payload);
  bom() lists every part with quantity, part number, material and mass.
  Points given as 'face@Component-1/x,y,z' are in assembly coordinates.
Result of this recipe: about 125 g frame (without electronics), centre of mass on the centreline.
"""

GUIDES["fixed_wing"] = """\
FIXED-WING PARTS: WINGS, FINS, TAILS, FUSELAGES

AIRFOILS
- sketch {type:'airfoil', naca:'2412', chord, origin:[x, y] (leading edge), angle} draws a closed
  NACA 4-digit section. Symmetric sections (0008-0012) suit fins, tails and fast small wings;
  cambered sections (2412, 4412) suit lifting wings at low speed.
- Wing: make planes at each span station with ref_plane(mode='offset', refs=['plane:Front'],
  distance=span_station) and sketch one airfoil per plane (root chord, tip chord, sweep by moving
  the origin back, washout by reducing angle), then loft(profiles=[root, tip]). Mirror the wing
  about the Front plane for the other side.
- Dihedral: offset the tip origin up by span * tan(dihedral).
- Fin or flat tail: extrude a fin planform (polyline with radius) to its thickness, or loft
  airfoils for a profiled fin.

FUSELAGES AND FAIRINGS
- Loft between ellipses (sketch type 'ellipse') on offset planes for the cross-sections, or
  revolve a spline half-profile about a centerline for a body of revolution; then shell(thickness,
  remove_faces=[...]) to make it hollow and add mounting bosses inside.
- Nose cones: revolve; ogive or elliptical profiles drawn as a spline.

STRUCTURE
- Wing spars: tubes or flat carbon strips at about 25-30 % chord, where the section is thickest.
- Keep skins at least 0.8 mm (machined aluminium) or 1.2-2 mm (printed polymer).
- Check centre of mass against the intended position (for conventional layouts roughly 25-33 % of
  the mean aerodynamic chord) with mass_properties on the assembly; about=[x, y, z] adds the inertia about
  that point, e.g. of a control surface (components=['Elevator-1']) about its hinge line.
"""

GUIDES["fasteners"] = """\
FASTENERS AND HOLES

CLEARANCE HOLES (ISO 273: fine / medium / coarse, mm)
  M2 2.2 / 2.4 / 2.6    M2.5 2.7 / 2.9 / 3.1    M3 3.2 / 3.4 / 3.6
  M4 4.3 / 4.5 / 4.8    M5 5.3 / 5.5 / 5.8      M6 6.4 / 6.6 / 7.0    M8 8.4 / 9.0 / 10.0
TAP DRILLS (coarse thread): M2 1.6, M2.5 2.05, M3 2.5, M4 3.3, M5 4.2, M6 5.0, M8 6.8.
Use hole(kind='tapped') so the drawing gets a proper thread callout and cosmetic thread.

SPACING
- Metal parts: edge distance (hole centre to edge) at least 2 x D, pitch at least 3-4 x D.
- Composite laminates: edge distance at least 3 x D, side distance and pitch at least 4-5 x D;
  avoid countersinks in thin laminates (keep the cylindrical part at least 1/3 of the thickness).
- Thread engagement: at least 1.5 x D in aluminium, 1 x D in steel or titanium; for threads that are
  reassembled often in aluminium or polymer, use helical inserts or, in polymer, heat-set
  inserts. The hole tool has no insert tables: drill the size the insert maker gives with
  hole(kind='simple', fastener='drill', size='Ø...') and call out the STI tap and the insert with add_note.

AEROSPACE PRACTICE
- Countersunk fasteners in aerospace are commonly 100 degrees (hole fastener='flat_head_100',
  standard='ansi_inch'); metric industrial ones are 90 degrees.
- Secure fasteners against vibration: self-locking nuts, threadlocker or lock wire; note it on the
  drawing with add_note.
- Do not put bolted joints in highly loaded fillets or at arm roots; move them at least 2 x D away.
"""

GUIDES["structures"] = """\
STRUCTURAL AND MANUFACTURING RULES OF THUMB

CNC MACHINED METAL (aluminium 6061-T6 / 7075-T6, titanium Ti-6Al-4V)
- Minimum wall 1.0 mm aluminium, 1.5 mm titanium; pocket floors 1.0 mm minimum.
- Inside corners need a radius at least the cutter radius (2-3 mm typical); deep pockets want
  corner radius >= 1/6 of the depth. Pocket depth <= 4 x cutter diameter.
- Fillet load-path transitions (radius >= wall thickness) to reduce stress concentration.
- Specify a general edge break with add_note (for example 'BREAK SHARP EDGES 0.2-0.5').

COMPOSITE PLATES (CFRP, G10/FR4)
- 2D profiles only (water-jet or CNC routed): sketch, extrude, through-cuts. No blind pockets.
- Inside corner radius at least 1.5 mm. Keep material between holes at least 2 x plate thickness.

ADDITIVE (PA12 SLS, PETG or PA12-CF FDM, metal LPBF)
- Walls: SLS 1.0-1.5 mm, FDM 1.2-2.0 mm (multiples of the nozzle width), metal LPBF 0.5-1.0 mm.
- FDM: avoid unsupported overhangs below 45 degrees from horizontal; orient load paths along layers.
- Holes for screws in polymers: design tapped holes as tap-drill size or use heat-set inserts.

STIFFNESS AND STRENGTH QUICK CHECKS
- Cantilever tip deflection d = F L^3 / (3 E I); rectangle I = b t^3 / 12; tube I = pi (D^4 - d^4) / 64.
- Bending stress s = M c / I with M = F L, c = t / 2. Keep s below yield (metals) or about 30-40 %
  of tensile strength (composites) for preliminary sizing; a stress engineer signs off.
- E: CFRP plate ~50 GPa, 7075-T6 72 GPa, 6061-T6 69 GPa, Ti-6Al-4V ~105-114 GPa, PA12 ~1.7 GPa.
"""

GUIDES["materials"] = """\
MATERIALS (exact names for set_material; use list_materials(search=...) to see more)
- 'CFRP plate quasi-isotropic (generic)': drone frames, plates, ribs. 1550 kg/m3.
- 'CFRP unidirectional 0 deg T700-epoxy (generic)': spars and tubes loaded along the fibre.
- 'CFRP woven 0-90 twill (generic)', 'Aramid-epoxy laminate (generic)', 'G10-FR4 glass-epoxy (generic)'.
- 'GFRP plate quasi-isotropic (generic)'. Wing and fairing cores: 'PMI foam core 52 kg-m3 (generic)',
  'PVC foam core 80 kg-m3 (generic)', 'XPS foam 33 kg-m3 (generic)', 'EPP foam 30 kg-m3 (generic)' (crash-tolerant),
  'Balsa medium 160 kg-m3 (generic)'. For skinned parts model the core as the part and add the skin mass
  (cloth areal weight plus resin) to the budget by hand, or model the skin as a shell body.
- '7075-T6 (SN)' and '7075-T6, Plate (SS)': high-strength machined aluminium.
- '6061-T6 (SS)': general machined aluminium, weldable. '2024-T3': skins and fatigue-critical parts.
- 'Ti-6Al-4VSolution treated and aged (SS)': high-strength, high-temperature fittings.
- 'AISI 4130 Steel, normalized at 870C': welded steel structure and fittings.
- 'PA12 SLS (generic)', 'PA12-CF FDM (generic)', 'PETG (generic)', 'Polycarbonate (generic)',
  'Polyetheretherketone (PEEK)', 'PEEK-CF30 (generic)': fairings, canopies, brackets, ducts.
The '(generic)' materials come with this server: approximate properties good enough for mass
budgets and early sizing, not for qualification. Replace them with supplier data for release.
"""

GUIDES["sheet_metal"] = """\
SHEET METAL (avionics trays, chassis, covers, brackets, clips, ribs)
Preliminary rules of thumb; the shop's bend tables and the material specification govern.

MATERIALS AND MINIMUM INSIDE BEND RADIUS (multiples of thickness t, 90 degree bends)
- 5052-H32 aluminium: 0.5-1 t. Easy to form, not heat treatable; covers, trays, enclosures.
- 6061-T6: about 1.5-3 t (bend 6061-T4 or O tighter, then age). General brackets.
- 2024-T3: about 2.5-4 t. Aerospace skins, ribs and clips; fatigue-critical parts.
- 7075-T6: about 5-9 t and prone to cracking; form in the O or W temper and heat treat, or machine instead.
- 300-series stainless (annealed): 0.5-1 t. Ti-6Al-4V (annealed): about 3-5 t cold, often hot formed.
- Bend across the rolling direction when the radius is near the minimum.
K-FACTOR: about 0.33 for radii below t, 0.40-0.45 for 1-3 t, 0.5 for large radii. Set the sheet's K-factor
with sheet_metal_base(k_factor=...) (a gauge table's K-factor is applied automatically); edge_flange, miter_flange,
sketched_bend, jog and hem can override it for their own bends. A bend deduction or allowance holds for one angle and
radius: give bends of another angle their own. Check the flat size from flat_pattern against the shop's bend allowance before release.

GEOMETRY RULES
- Flange length at least 4 t (shorter flanges do not form cleanly in a press brake).
- Holes and slots at least 2.5 t + r from a bend (measured to the hole edge), or they distort.
- Hole diameter at least t; at least 2 t of material between a hole and the edge of the sheet, and for fastener holes
  their centre at least 2 x hole diameter from it (see fasteners). dfm_check looks for all of these.
- Keep one bend radius and one thickness per part. Relief cuts where a bend runs into an edge are
  added by SolidWorks; adjacent flanges at different angles can collide at the corner (rebuild
  warning, flat pattern fails): leave a gap or use the same angle.

RECIPE: AVIONICS TRAY
1. start_sketch('plane:Top'); sketch rectangle of the outer footprint; finish_sketch.
2. sheet_metal_base(thickness=1.6, bend_radius=1.6) for 5052-H32. 6061-T6 cracks at that radius: give it
   bend_radius=3.2 to 4.8, or bend it in the T4 or O temper and age it afterwards.
3. edge_flange(edges=['edge@0,0,W/2', 'edge@0,0,-W/2'], length=H) then the two short sides; the
   flange rises on the side of the face the edge belongs to. Or one miter_flange along the chain of
   edges in order (mitred corners with a small rip gap), which keeps the corners tidy for welding.
4. Mounting holes with hole(...) on the floor and flanges (keep them 2.5 t + r from the bends).
5. set_material, custom_properties; flat_pattern() to read the blank size and bend count.
6. save_document, then flat_pattern(export='part_flat.dxf') for laser or punch programming.
Open sections (L brackets, U channels, hat stiffeners): sketch the open profile on a plane and use
sheet_metal_base(..., depth=length).
"""

GUIDES["release"] = """\
BEFORE CALLING A PART DONE
- check_geometry ok, list_features without rebuild errors, sketches fully defined where practical.
- Material set; custom properties PartNo, Description, Revision, Material, DrawnBy, and the
  ExportControl marking if your organisation requires one.
- Datums on the faces that locate the part in the assembly (primary on the largest mounting face),
  flatness on that face, position tolerances on mounting holes (diameter_zone, MMC where they are
  clearance holes for fasteners), surface finish on functional faces.
- create_drawing with the right projection (third angle for ASME, first angle for ISO); check the
  views with screenshot, add a section through holes or pockets, and general notes (material,
  finish, edge breaks, unspecified tolerances).
- release(dry_run=true) lists what is still in the way. Fold sheet metal first (flat_pattern(action='fold')): a flat part is not released.
  An assembly goes out with its new and changed parts in one call, components='release' (ask the user for their revisions), or
  release the parts first and then the assembly with components='check'.
- export STEP for suppliers and PDF of the drawing; save everything.
- Tell the user what an engineer still has to verify.
"""

GUIDES["tools"] = """\
WHICH TOOL DOES WHAT

DOCUMENTS AND THE MODEL TREE
- sw_info: SolidWorks version, licences and open documents. new_document, open_document, activate_document, save_document, close_document.
- import_file: STEP, IGES, Parasolid, STL and other neutral files of bought-in parts; an import has no features to edit by dimension.
  repair=true mends missing faces, openings and loose surfaces, also in the open part (no path); check_geometry says what is wrong and
  where. replace='motor.step<1>' reads the file again once its new revision was saved over it; own features stay where the faces are still
  in the same place. convert_to_features() turns a whole imported part into features with dimensions (it breaks mates and dimensions on
  the part; save first), convert_to_features(faces=[...], what='holes'|'fillets'|'pockets') single ones of them.
- list_features (rebuild errors, broken mates), dimensions and set_dimensions, edit_feature, feature_action (suppress, unsuppress,
  delete), undo, rebuild. list_faces and list_edges give references with position, size and direction.

SKETCHES
- start_sketch(on='plane:Top' | 'face:N' | 'face@x,y,z' | '3d') returns how sketch X/Y map to model space. sketch() takes sketch
  coordinates, or model coordinates with coords='model'. Entities: lines, circles, arcs, rectangles, slots (straight or on an arc),
  polygons (radius or across_flats), splines, curves from equations, bolt circles, hole grids, airfoils (NACA or a .dat file), engraved
  text (straight, round an arc, or along an edge or curve), and outlines from DXF files (type dxf: compare the size it answers with what
  the part should measure). polyline with radius draws any rounded outline; mirror:'both' makes symmetric copies (2D sketches, not text).
  A call that fails draws nothing.
- modify_sketch: trim, offset, mirror, convert edges, relations and driving dimensions (add, delete), move or delete items.
  list_sketch(check=true) says where an outline is open, crossed or doubled; list_sketch(relations=true) shows what holds it.
- A 3D sketch gives sweep paths; its relations (along_x/y/z) and dimensions (true length) define routes fully.
- finish_sketch after edit_sketch also returns the new volume and rebuild_errors, the features that fail now.

FEATURES
- extrude: boss or cut (normal_to_sheet=true: walls square to a bent sheet); up_to a face or plane (also with an offset), a body or a
  corner; thin= for walls from open profiles. revolve, sweep (also hollow, with thin), loft.
- hole: plain, counterbore, countersink, tapped, at exact positions; end='up_to_next' drills through one wall or lug only.
  cosmetic_thread; helix for springs and modelled threads.
- fillet (constant, asymmetric, conic, variable with control points, face, full round), chamfer, shell, draft (volume_change_mm3 tells
  which way it leaned), rib (stiffeners between walls, or a grid in a tray), dome, wrap (text and outlines round a shaft or cone).
- linear_pattern, circular_pattern (skip= leaves instances out), driven_pattern (table, sketch, curve), mirror. A note in a pattern's
  result tells of copies that missed the part.
- ref_plane (also square to a path for sweep profiles, tangent to a cylinder, through three points), ref_axis, coordinate_system (named
  frame for inertia, machining or inspection: mass_properties and export take it).
- curve: through points, projected onto faces, or composite: paths and guides for sweeps.
- tube_route: bent tube, pipe, rod or harness run from corner points, with cut length and bend table (action='check' only calculates,
  'table' reads a tube that is there).
- edit_feature changes a feature's end, depth, radius, thickness, pattern count, angle or gaps, what a pattern or mirror copies, hole size
  and thread depth, helix pitch, body move, wrap depth, flange length and bend angle, or how bodies are combined, and re-bases reference
  planes and axes. broken_later in its result names later features that the change broke.

BODIES AND SURFACES
- list_bodies, combine, move_body, split_body, delete_body; 'body:Name' names one. indent presses one body into another with an even
  clearance and wall (inserts, blisters).
- surface (extrude, revolve, loft, boundary, sweep, offset, planar, ruled, extend, untrim), trim_surface, fill_surface, knit_surfaces
  (into a solid when closed), thicken (skins), replace_face (put a face of a solid on a surface).
- mould_split: core and cavity blocks for moulds and layup tools: flat, along a parting surface, or parting='auto' to find the parting
  line on the part. parting.opens says whether the halves come apart. Run draft_check first.
- delete_faces and move_faces (by a distance, translate=[...], or about an edge or axis by an angle) edit directly, for example an
  imported part.

SHEET METAL AND WELDMENTS
- sheet_metal_base (closed outline or open profile), edge_flange (whole edge, a tab with width or between, or a swept flange round arcs),
  miter_flange (length, or profile=[[out, up], ...]), lofted_bend (transitions such as round to square, from two open sketches), jog
  (joggles), hem, sketched_bend, cross_break (creases that stiffen a flat panel), sheet_metal_gusset (ribs pressed into a bend),
  closed_corner (also corner reliefs, broken corners), convert_to_sheet_metal, forming_tool (dimples, flanged holes, louvres, ribs),
  create_forming_tool. Bends take k_factor, bend_deduction, bend_allowance or a gauge_table; a deduction or allowance holds for one angle
  and radius.
- flat_pattern: blank size, bend_schedule for the press brake, flatten, DXF export; 'unfold', cut across the bend, then 'fold'.
- structural_member: tube, bar, angle, channel along sketch lines; align_to, angle and mirror turn the profile, profile_axes in the result
  says how it lies, gap leaves room for the weld. trim_members (corner='end' also copes round tubes, with a template), end_cap, gusset,
  weld_bead (where separate bodies meet, with length and mass; drawing_table(kind='weld') lists them), cut_list (masses, plate sizes,
  stock_length for a saw plan, CSV).

CHECKS
- screenshot returns an image; section='plane:Front' cuts the model open for it; labels='faces'|'holes'|'components' numbers them.
  selection(action='pick', points=[[x, y]]) turns pixels of the last screenshot into references; selection() reads what the user has
  selected.
- recognize_features: holes, pockets, slots and bosses with sizes, positions and references from any part, also an imported one; skipped
  and face_counts say what was not recognised.
- mass_properties (components=[...], about=[x,y,z], by_component for balance), bounding_box, check_geometry, measure (distance_mm is the
  clearance), cavity_volume (what a tank holds up to a level), draft_check (undercuts and missing draft), dfm_check (sheet metal,
  machined, printed or moulded part against shop limits, wall thickness and tool reach when asked; read not_checked as well as findings).
- tolerance_stack: worst case and RSS; result={between: [ref, ref]} with contributors named by dimension moves the model's own dimensions
  and measures the gap; lower and upper for limits on one side of nominal; angles or sensitivities for 2D and 3D, formulas, GD&T zones.
- member_check: bending, deflection, twist, buckling and margins of one member, by shape and size or section='face@x,y,z'; say with
  load_at where the load acts on a channel or angle. frame_check: the open weldment or members=[...] under supports and loads (reactions,
  margins, buckling, frequencies). joint_check: bolt patterns, preloaded bolts, fillet welds, lugs. plate_check: panels under pressure,
  panel buckling, holes. Loads are limit loads, strengths come from the user or their design allowables. They are for sizing, not a
  released stress analysis.

ASSEMBLIES
- insert_component (origin at position; positions=[...], rotation, configuration), edit_component (move, turn, fix, hide, resolve, swap
  configuration or file), list_components (position; constrained: fully, under, over).
- add_mate: coincident, concentric, distance and so on, limit_distance and limit_angle travel stops, width, symmetric, gear, slot, hinge,
  rack_pinion, screw, universal_joint, cam, path (path_orientation: tangent or two_point turns the part with the path). A mate that
  over-defines the assembly is refused and taken out again. list_mates: what each mate holds, its value and limits, and what can still
  move.
- interference_check: also inside sub-assemblies; minimum_clearance also gives what comes too close; contacts are in touching, parts it
  could not check in file_missing. bom: mass budget; one line per configuration, top_level_only=false lists the parts of every level.
- motion_range: exact positions, ratios, clearances and end stops of a mechanism over the travel of a mate or a part; use it first.
  motion_study: motion over time (motors by rpm, a set move, a swing, a table or a formula; gravity, contacts between named parts,
  springs; limit_mates_off tells which angle limits were passed), exploded_view (incl. radial steps, and steps that turn), subassembly
  (form, dissolve, save_out).

ENGINEERING DATA
- set_material, list_materials, custom_properties (part number, revision, export-control marking), document_settings (units, ASME or ISO).
- equations (values in the document's units, see value_units; write units in expressions: 10mm). configurations: set_dimensions and
  feature_action take configurations=[...]; feature_action(unsuppress) brings back only the named features. configuration_table builds a
  dash-number family from rows or from an .xlsx or .csv file (from_file; compare=true first lists the differences) and writes one
  (save_as).
- add_datum first, then add_geometric_tolerance (composite frames, projected zones), add_datum_target, add_surface_finish: on part faces
  and on component faces in an assembly, carried into drawings. annotation_views groups them in named views by viewing direction; dimxpert
  applies a complete scheme from chosen datum faces (values={'position': 0.1, ...} in mm), puts on or takes off single datums, sizes,
  places and frames (add, remove), takes over a scheme (import_scheme), changes single tolerances (set_tolerance) and writes an inspection
  list (export_list).

OUTPUT
- save_document: another existing file is only replaced with overwrite=true. close_document: a part that an open assembly or drawing uses
  stays loaded with its unsaved changes; close those first to discard them.
- export (its warning names envelopes that go out and hidden parts that do not; pmi_warning: tolerances did not get into the STEP file, so
  send a drawing or an .eprt as well): STEP AP242/AP214/AP203, IGES, Parasolid, STL and 3MF with mesh={'deviation': 0.02}, PDF, DXF, DWG,
  PNG; replaces a file of the same name and says so.
- create_drawing: standard views, model dimensions and GD&T; sheet_format='iso' or 'ansi' adds border and title block (ISO formats for A4
  are portrait: sheet='A4V'). section_view (exclude=[shafts, bolts] leaves components uncut), detail_view, projected_view, auxiliary_view,
  broken_view, breakout_section, add_view (also flat_pattern and exploded), edit_view (move, rescale, configuration, display, centre
  marks, crop before a detail is made from the view, alternate_position, delete), drawing_views (what is on the sheets), sheets, add_note
  (also with a leader to an edge, or a flag), add_weld_symbol. Views take the next free letter unless label is given; a cut that meets no
  material is refused.
- drawing_dimension (also hole_callout and ordinate), view_dimensions (arrange, text such as 4X, tolerances; ISO fits are checked and
  their limits returned; of= names a size inside a hole callout), drawing_table (bom with balloons: parts, top_level or indented; revision
  block; hole table; weldment cut list; bend table of a flat pattern; in free space unless given a position). drawing_check before the
  drawing goes out: annotations that lost their feature, texts on each other or on the title block, missing or doubled dimensions, empty
  title block fields, each with what mends it; ok: null means that something could not be checked (not_checked).
- release: revision, issue files, checksummed log; no PDM needed. dry_run=true first lists everything in the way; components='check' or
  'pack' for assemblies, 'release' for an assembly with its new and changed parts (ask the user for component_revisions); it issues the
  configuration that the drawing shows, and a dash number under the PartNo of its configuration. One that fails is taken back, so fix the
  cause and call it again. release_status: what is released, and whether files changed since; where_used='part.sldprt' before a shared
  part is changed (ambiguous: a copied folder has a file of the same name; open the assembly and ask again).
"""

TOPICS = ("workflow", "tools", "multirotor", "fixed_wing", "fasteners", "structures", "sheet_metal", "materials", "release")


@tool(READ_ONLY)
def design_guide(
    topic: Annotated[Literal["workflow", "tools", "multirotor", "fixed_wing", "fasteners", "structures", "sheet_metal", "materials", "release", "all"], Field(description=(
        "workflow: how to approach any design request; tools: which tool does what, and what their results tell; multirotor: drone frames incl. sizing, "
        "mounting patterns and a step by step recipe; fixed_wing: wings, fins, fuselages with airfoils and lofts; "
        "fasteners: clearance and tap sizes, edge distances; structures: machining, composite and additive rules and "
        "quick strength checks; sheet_metal: bend radii, K-factors and a tray recipe; materials: which material names to use; "
        "release: checks before a part is done."))] = "workflow",
) -> str:
    """Engineering guidance and step-by-step recipes for designing aerospace and defence hardware with
    this server. Call it first when asked to design something (for example "build an interceptor
    drone frame"), then choose dimensions, state assumptions and build."""
    if topic == "all":
        return "\n\n".join(GUIDES[t] for t in TOPICS)
    return GUIDES[topic]
