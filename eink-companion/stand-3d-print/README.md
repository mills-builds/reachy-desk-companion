# 3D-Printed Enclosure & v5 3-Angle Desk Stand

Parametric CadQuery design and ready-to-print STLs for the Waveshare 7.5" e-Paper V2 (800×480) + SEENGREAT ESP32-C6 driver board (plus optional 3.7V 750 mAh LiPo, 7 mm thick, PH2.0 2-pin).

## Print Parts (`stl/`)
| File | Part | Suggested Filament / Notes |
|---|---|---|
| `print_white_faceplate.stl` | Front bezel / faceplate | Matte White PLA, face down on smooth or textured plate |
| `print_black_body.stl` | Rear enclosure body | Black or White PLA, 0.20 mm layer height, 15–20% gyroid infill |
| `print_black_door.stl` | Rear service / battery door | Black PLA, 0.20 mm layer height |
| `print_black_stand_3angle_v5.stl` | **v5 3-angle cradle stand (12° / 20° / 28°)** | Black or Grey PLA/PETG, 3 walls, 20% infill, **no supports needed** (45° self-supporting USB-C chamfer + full-depth cheek buttresses + R3 stress-relief fillet) |

## Rebuilding the v5 Stand STL from CadQuery Source (`cad/`)
```bash
cd eink-companion/stand-3d-print/cad
python3 build_3angle_v5.py
```
Requires Python + `cadquery`.

## License
Apache License 2.0 (same as repository).
