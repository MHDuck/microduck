# Policies

The ONNX policies `robotd` runs. The active policies use `obs[1,61] -> actions[1,14]`;
`robotd` checks that at load rather than discovering it mid-stride.

## This is a temporary home

**These belong on the Hugging Face Hub**, delivered as a `model` updater component that
versions independently of the daemon — a gait retrain should not need a daemon release, and a
daemon fix should not re-download 6 MB of unchanged weights. `deploy/updater.toml` already
describes that component and deliberately leaves it unconfigured until the repos exist.

They are vendored here because they were not on the Hub yet and the daemon cannot move without
them. Committing them makes a release self-contained, which is the property that makes the
update path testable end to end: one `robotctl update apply` turns a standing robot into a
walking one.

Removing this directory later is the whole migration: point the `[policy]` paths in
`deploy/robotd.toml` at wherever the model component installs, and drop the `--include`
lines from `.github/workflows/dev.yml`, `.github/workflows/_build-release.yml` and
`scripts/dev-push.sh` — all three, and `xtask`'s `every_policy_in_the_repo_is_packaged`
test is what keeps the three lists honest until then.

## Provenance

`kp30.onnx` is the supplied Kp=30 model, with ONNX run metadata
`2026-10-14_21-23-05_velocity`. Its observation layout, joint order, home pose, action
scale, and embedded normalization match the `walk.onnx` contract below. Its SHA-256 is
`abf8bec01e402c006c67e1dca2cc2ef606a6bb6173844cc0203d0f7c1341b789`.
To use this model, set `policy.walk` to its path in `deploy/robotd.toml`, with
`policy.gain=30` and `safety.limp_fall_pose_gain=30`, Kd/Ki=0/0, 50 Hz, action scale
1.0, and no action low-pass. Disable the upstream skill networks, which were not
trained with this actuator recipe.

`walk.onnx` comes from `/home/xh/microduck_rl/logs/rsl_rl/velocity/2026-10-14_19-34-48_velocity/2026-10-14_19-34-48_velocity.onnx`,
checkpoint 21500. It includes the observation normalizer and uses the HD1910 M6 model,
Kp/Kd/Ki = 5/0/0, 50 Hz, action scale 1.0, and no action low-pass. Its SHA-256 is
`c18e05ef4b72650f6bc8a0bf5d2f40910cdd2798e44e58dd3095da15e1169642`.
To return to this model, set `policy.walk` to its path, `policy.gain=5`, and
`safety.limp_fall_pose_gain=5` together.

The other policies were copied from `apirrone/microduck_runtime` at commit `5f3b314` (`roulade.onnx` at `7e4ab6d`,
where it first appeared), dereferencing the symlinks that repository uses to give stable
names to specific training runs:

| here | there | role |
| --- | --- | --- |
| `alpha_walking.onnx` | `BEST_alpha_walking_rough.onnx` | walking / velstand |
| `alpha_stand.onnx` | `BEST_alpha_stand_body_control.onnx` | standing + body-pose |
| `alpha_sitstand.onnx` | `BEST_alpha_sitstand.onnx` | sit ↔ stand (posture flag) |
| `alpha_ground_pick.onnx` | `alpha_ground_pick.onnx` | ground pick (phase command) |
| `ball_kick_left.onnx` | `ball_kick_left.onnx` | left-leg kick |
| `ball_kick_right.onnx` | `ball_kick_right.onnx` | right-leg kick |
| `roller.onnx` | `BEST_roller.onnx` | roller-mode locomotion |
| `roller_crouch.onnx` | `BEST_roller_crounch.onnx` | roller-mode crouch (ground-pick slot) |
| `roulade.onnx` | `roulade.onnx` | forward roll (Mjlab-Roulade-MicroDuck) |

(`roller_crouch` also fixes the upstream file name's typo.)

The names here are the *roles* — what `deploy/robotd.toml` asks for — not the training runs.
That indirection is deliberate and worth keeping: swapping which run is "the walking policy"
should not mean editing config on every robot.

## Why the 61-D family only

The prototype also ships a 51-D family (`3 gyro + 3 gravity + 42 joints + 3 command`, the
legacy `[vx, vy, vtheta]` command). 61 is the same sensors with the unified 13-value command
(`[vel(3), head(4), body(6)]`) this daemon builds — the only observation it builds. A 51-D
file fails at load with one precise line naming both widths:

```
policy unavailable: .../walking.onnx: observation width is 51, expected 61
```

That shape check earned its place: it turned a wrong-policy mistake into a diagnosis instead
of a robot moving in ways nobody could explain.

## Trying your own

### HOME alignment with servo-web

The hardware HOME is `duck-control/src/model.rs::DEFAULT_POSITION`, the same radians
as servo-web's built-in standing pose. Every network reads its own `default_joint_pos`
and `joint_names` ONNX metadata at load and computes, for the 14 policy joints:

```text
offset = hardware_home - onnx_home
servo_target = onnx_home + action_scale * action + offset
policy_position = measured_position - offset
observation_joint_position = policy_position - onnx_home
```

With no extra correction, zero action targets the servo-web stand, which reads as zero
joint displacement to the policy. It also keeps the same hardware HOME across network
switches, init and stop ramps. The mouth (bus ID 34) gets no offset and stays outside the
61D observation / 14D action contract. Each network's HOME and offset appear in the
`policy HOME aligned to servo-web stand` load log. Missing both metadata keys uses the
legacy HOME with a warning; incomplete, nonfinite or incorrectly ordered metadata fails
loading before inference.

For the HOME in the supplied screenshot, the nonzero offsets would be
`left_hip_roll=-0.1573`, `neck_pitch=+0.1000`, `head_pitch=+0.3000`, and
`right_hip_roll=+0.0800` radians. These are an example, not hardcoded values: the current
vendored models contain a different HOME, so their offsets are calculated from their
actual metadata. Do not add these offsets again to `DEFAULT_POSITION`.

Servo-web's “站姿” button can instead select a saved pose whose name contains “站姿”.
That file is separate per-robot state; it is not the built-in stand and is not imported
by this alignment. Changing servo EEPROM zero calibration also requires rechecking
the saved pose and hardware HOME.

### Fixed extra joint offset (no capture required)

`[policy].joint_offset` is a directly configured array of 14 radians. It is added to
each loaded network's HOME alignment once, independently of action scaling. Targets
add it; measured joint positions subtract it before observations are built. This
retains ONNX control and does not derive a new correction from the configured offset.

```text
servo_target = original_policy_target + joint_offset
policy_position = original_policy_position - joint_offset
```

The order is left hip yaw/roll/pitch, left knee/ankle, neck pitch, head pitch/yaw/roll,
right hip yaw/roll/pitch, right knee/ankle. Mouth ID 34 has no slot and is never offset.
Init/stop HOME ramps keep the existing servo-web reference; fixed extra offsets apply
while ONNX drives, including StandUp, walking and skills. Velocities and raw previous
actions are unchanged. No pose capture or calibration JSON is required; leave the
optional `stand_calibration` unset when using this manual workflow.

Edit `joint_offset` in the existing `[policy]` section of `deploy/robotd.toml`, then run
`./xh_push.sh --build radxa@192.168.3.122` from the master checkout. Each network logs
`fixed policy joint offset applied` with both the configured and total offsets.
The checked-in array is zero until confirmed values are entered.

For illustration only, the difference between the initially supplied screenshot HOME
and servo-web's built-in reference is:

```toml
joint_offset = [0, -0.1573, 0, 0, 0, 0.1, 0.3, 0, 0, 0, 0.08, 0, 0, 0]
```

The current `standup_hd1910_v6.onnx` metadata differs from that screenshot. This example
is not an automatic calibration for that model. Use confirmed values in the same joint
coordinate convention; a zero array retains existing behavior.

### Optional measured standing-pose calibration

HOME alignment alone does not force a policy's stationary actions to zero. To shift
the actual standing posture while retaining ONNX control, an optional
`policy.stand_calibration` JSON adds a measured correction to the standing network's
alignment, in both actuator targets and observation feedback. It also applies while
that same network performs StandUp; walking and other skill networks keep their own
uncorrected alignment. No fixed-pose hold replaces the policy.

First capture the **uncalibrated** robot after Enter has completed and it is standing
freely, with no commands or hand support. On the board, run the capture script from
this checkout (or copy it to `/tmp`):

```sh
python3 /tmp/capture-stand-calibration.py --out /home/radxa/stand-calibration.json
```

The script sends only `hello` and `robot.subscribe`; it never starts services,
enables torque or sends motion commands. It reads the board's configured standing
model and servo-web's official stand/directions, and requires a continuous three-second
window with fresh IMU data, completed recovery, zero requested/applied movement,
joint travel within 3 degrees and tracking error within 6 degrees. It writes a new
candidate file without overwriting an existing one:

```text
extra_offset = servo_web_official_stand - mean_measured_standing_position
```

Review the candidate, then add this key **inside the existing `[policy]` section** of
the local `deploy/robotd.toml` before the next `xh_push.sh --build` deployment:

```toml
stand_calibration = "/home/radxa/stand-calibration.json"
```

The runtime rejects a different model SHA-256, a nonfinite value, an incorrect array
length, or a correction exceeding 0.35 rad per joint. There are 14 values in policy
order, with no mouth slot. Omission or `"none"` disables measured correction. The JSON
lives outside the release and is preserved across code updates.

This is a measured candidate, not a guarantee of the final posture: altered geometry
can change the IMU feedback and policy response. Verify standing and transitions after
applying it. Capture currently supports first calibration only; it refuses when a
calibration is already configured. Repeat from an uncalibrated runtime after changing
servo zeros, directions, model, gains, action scale or IMU mounting.

### Policy paths

No release needed — `deploy/robotd.toml` takes absolute paths:

```toml
[policy]
walk  = "/home/radxa/my_walk.onnx"
stand = "/home/radxa/my_stand.onnx"
```

Then `sudo systemctl restart robotd`. A policy that fails to load is reported through
`robot.health` as `policy unavailable: <reason>` while the loop keeps ticking and holding its
pose, so a bad file is visible without putting the robot on the floor.
