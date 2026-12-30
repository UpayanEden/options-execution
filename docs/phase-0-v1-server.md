# V1 server reference for Condor parity

Read-only observation on 30 December 2026 at approximately 13:47 IST (08:17 UTC). Use the packaged source in the V1 execution container, together with its mounted configuration and independent premium-exit worker, for Phase 4. The local working tree and host Git checkout differ from the container. The source and settings below establish what was installed. No strategy was running in a recognized Condor runner process at the time of the check.

## What was installed and running

| Read-only command or measurement | Result |
| --- | --- |
| `docker inspect --format '{{.State.Status}} {{.State.FinishedAt}} {{.State.ExitCode}}' options-web` | `exited 2026-12-29T23:16:06.128444577Z 255` |
| `docker inspect --format '{{.Image}}' options-web` | `sha256:4d98db4eaa0879628ac62e6ad81ae89e7a3c04459261ef9af85ed175811e044f` |
| `systemctl is-enabled condor-premium-exit.service` | `enabled` |
| `systemctl show condor-premium-exit.service -p ActiveState -p SubState -p Result -p ExecMainStatus -p NRestarts` | `ActiveState=activating`, `SubState=auto-restart`, `Result=exit-code`, `ExecMainStatus=1`, `NRestarts=2121` at observation |
| Filtered unit directives and worker checksum | The enabled unit feeds the host worker to Python through `docker exec` in `options-web`. The worker file and the previously audited local copy have the same SHA-256, `680d79fbf3f50a379c65cf648c49b934977cd06d7eb1be7e3e9db90d0e8ee62c`. |
| Filtered inspection of running containers and recognized Python runner entry points | The running container with a Condor module at the standard paths was Compose service `options-alerts`, running `smtp_alerts.py`. Process arguments matched none of `run_live.py`, `shifting_condor_live.py` or `run_auto_trader.py`. The check did not query account positions or other hosts. |
| `git -C /opt/options-execution rev-parse --verify HEAD` | Host checkout `29f8c79b67b5724dc45821c536b8e9d02f76e534`. Its runner hash begins `9197700f`, the container's begins `97e97d97`, and the local working copy's begins `528e1cbf`. |
| Bind-mount inspection | No mount over the packaged Condor Python modules was found. The live YAML file is mounted from the host. Its checksum was `3275a26a5b0319b46a3e671b215ae793359a3b87f93a7b5ddf91abb572a5bd93`. |

**Operational implication.** At observation the premium-exit unit could not execute its worker in its configured, stopped container. If there were open positions, that unit was unavailable to manage their exits. Current exposure, alternative management arrangements, the cause of the container exit and profitability were outside the check. No service, broker session or trade was modified.

## Differences that affect the migration

- **Server settings.** The stored YAML specifies live mode, 85% profit target, 1% shift distance, 2% wing width, 5–50 DTE, 09:30 start, 15:00 end, 20-minute entry buffer and re-entry enabled. The effective latest entry start is just before 14:40 IST. The local audit had 18–50 DTE, a 14:00 end and re-entry disabled. Stored mode does not prove process health.
- **Exit calculation.** The packaged monitor tests profit before either shift (`live/shift_monitor.py:451–503`). The packaged profit helper uses running credit and the previous exchange session (`live/roll_policy.py:20–46`), then the runner rechecks it before submitting (`live/condor_runner.py:1204–1217`). The independent worker has its separate 85% full-depth rule. The requested 50% and proximity-plus-25% exits use the original entry credit as denominator. The server records this at entry (`live/condor_runner.py:1108–1109`), but on older recovered records it can fall back to running credit (`live/condor_runner.py:1992–1993`). For V2, verify original entry fills if this fallback could have substituted a shifted basis.
- **Failed shifts.** The packaged `live/shift_pairs.py:23–72` can sell back an unused replacement hedge and has a sequential retry path. In `live/condor_runner.py:1757–1796`, a terminal, restored inventory can resume its prior state after posting hedge cash and scheduling a retry. Verified residuals can become `HOLD_OPERATOR`; uncertainty leads to `NEEDS_RECON`. Include hedge round-trip cash, partial short fill and lost acknowledgement as distinct parity cases. The local zero-fill example alone does not cover these outcomes.
- **Risk.** The packaged runner refreshes realized daily P&L from the store and has an optional open-loss check using executable marks (`live/condor_runner.py:1350–1381`). The daily-P&L field passed to the entry guard remains zero at line 963. Preserve the separate evidence for entry guard, realized-loss switch and account open-loss check.

## Source fingerprint manifest

Read 19 allowlisted modules with `docker cp options-web:/app/<module> -`, parsed them as Python source locally and compared the exact bytes against the working tree. No module was imported or run. Temporary source copies are local audit material. These checksums identify the files to re-export if scratch storage expires.

| Packaged module | SHA-256 | Local working copy |
| --- | --- | --- |
| `execution/models.py` | `2d58c8c39600b1af6423efc1865b5461092c87519e78ec12ad5049d81bd68574` | Differs |
| `live/broker_sync.py` | `d8a146e2e901f31d97e8b2fac90e7b18ea96e735ce7608f166370aff8f57670d` | Differs |
| `live/capital_manager.py` | `b2fbae0cb917c142daa3de3d4440a8cb31924e0f97ef57e442ce69e9acb62fe7` | Identical |
| `live/condor_runner.py` | `97e97d973f01092f71444f58d4fe844472217137a3037d9ac2432f26ed8e15c6` | Differs |
| `live/config.py` | `c14772fcaa75c58ca7cdf8e18e3878912cc01892b706152487d5b5f6cd189a49` | Differs |
| `live/exchange_calendar.py` | `223f7a3dd9ed967fa04d821475b0550c5584ca3e8a242d2d60f2dc682ddb1db9` | Identical |
| `live/execution_lock.py` | `188d797361b05038197c0decea862d56cbf7f85f84ab9a93db21e7ee1379900f` | Identical |
| `live/guard_layers.py` | `d90889ff472cc5442a200cfa802a6ce6abcb72e912902077298f410aa1dcf02a` | Identical |
| `live/leg_sheet.py` | `7af424340fa361067e485ef0042e86627f71bc0d1e5fcd042309aac8cd5170c8` | Differs |
| `live/margin.py` | `4bef213c9e944867f063663d4d636e509561da0257c89e18b166b83c0f02aa8a` | Identical |
| `live/operations.py` | `08930b424f016e1559e6a613b7215878cb04cd0a65b9cc134e38d86d130cb949` | Identical |
| `live/order_throttle.py` | `1a82c850dcd0db28d721044fe10dc222bec1feb2c19f397f976d5e10521a0e9b` | Identical |
| `live/position_store.py` | `90dbb861db706afac4ec0cec00c37a4a7e24a1a3155959bde91f61e803e7af03` | Differs |
| `live/recovery.py` | `bfa7c9329600c93371321004a1d0958847c75d6edfa69dbce88474e7670e45b2` | Identical |
| `live/roll_policy.py` | `7c2946d39bcb0e0394691c95a355b35941aa49ba461d486959fc3c60f30b2ff6` | Identical |
| `live/shift_monitor.py` | `ea2490c22e24c62f7445648c96ac669a5cf54179319a415a626604942fa89955` | Differs |
| `live/shift_order_manager.py` | `94fad02567419406b6bcc740799a9e33b530c92a87af138fdc34df214b2795b7` | Differs |
| `live/shift_pairs.py` | `cb2195a98c4612bbf37e49f872a02089d43dab16b4e43dec63ef863031ba9480` | Differs |
| `live/spread_strikes.py` | `60b48e4791edc3f290a5df87e4e786dfb0894b2b8172e3cdfa7433d9e243acce` | Identical |
