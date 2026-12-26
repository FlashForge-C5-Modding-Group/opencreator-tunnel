# Kalico notes for the tunneled Pi

Every install runs Kalico, so `pi/config` (including `printer.motor.cfg`) is
written for it. The configs are synced from opencreator-fs; see the main README
("OpenCreator Updater" and "Development").

The tunneled printer.cfg sets `pressure_advance_smooth_time: 0.06` on all
four logical extruders. The shared eboard step pin has about 1086 steps/mm
(16 microsteps, 6.5:1 gearing, 19.15 mm rotation distance). With PA 0.4, the
old 0.02 second smoothing generated bursts near 240,000 steps/s and caused
`Stepper too far in past`. The longer smoothing window spreads the PA motion
without lowering XY velocity or acceleration. It may change corner extrusion,
so inspect print quality and retune PA if needed. A slicer command that
explicitly sets `SMOOTH_TIME` will override this setting.

The Kalico `MANUAL_STEPPER` parser requires an integer for
`STOP_ON_ENDSTOP`. The unlock macro in `printer.motor.cfg` therefore uses `STOP_ON_ENDSTOP=1`,
which stops on the gear-stepper endstop and requires it to trigger.
The old `SYNC=0` was removed from that command because Kalico's homing
branch does not use `SYNC`; it waits for the endstop move to finish.

G28 intentionally homes X and Y one at a time, with a retract and slower
second pass on each axis. `safe_z_home` also makes a 10 mm clearance hop at
3 mm/s before an unhomed move, which takes several seconds. The homing
start delay in Kalico is only 1 ms. No homing speed or clearance was changed
here because those movements protect the attached tool and nozzle.

## MPC hotend control

MPC is opt-in and Kalico-only. `printer.cfg` already includes
`printer.mpc.cfg` (safe on PID; its helpers check for `control: mpc`), with the
four hotend MPC blocks commented out at the end of that file.

1. Uncomment the `[extruder]` through `[extruder3]` blocks at the end of
   `printer.mpc.cfg` (under `~/printer_data/config/`). They set
   `heater_power: 36`. If yours already say `heater_power: 50`, change all
   four to 36 and recalibrate (step 3): saved MPC values scale with it. See
   [heater power](../../../opencreator-fs/config-docs/CREATOR5_MPC.md#heater-power).
2. Remove each extruder's `control = pid` from `printer.cfg`'s `SAVE_CONFIG`
   block, since saved values override includes.
3. Restart and run `C5_MPC_CALIBRATE` (all tools) or
   `C5_MPC_CALIBRATE TOOL=n`. `TARGET=` defaults to 250 °C; calibration saves
   once at the end unless `SAVE=0`.

Update both Kalico and the config macros for automatic virtual-SD startup
to set Orca material properties for **all four tools**, including later tool
changes, without Orca edits. MPC must be enabled and calibrated first.
Missing/unknown materials restore configured defaults; this is not filament
sensing. Material setup does not select, heat or purge extra tools:
`TOOL`/`TOOLS` still control physical startup preparation independently.
An explicit `C5_PRINT_START` in the header bypasses automatic start/material
injection and owns its material arguments. See the canonical
[`MPC guide`](../../../opencreator-fs/config-docs/CREATOR5_MPC.md)
for bounded header/trailer handling, manual material parameters, calibration,
temperature waits and PID rollback.

Native and tunneled installations use the same material defaults. See the
[complete defaults table](../../../opencreator-fs/config-docs/CREATOR5_MPC.md#material-defaults)
for every supported material's density and heat capacity, estimate caveats
and source references.
