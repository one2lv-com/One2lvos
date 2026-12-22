# Real terminal on the phone (Termux + Ubuntu)

An APK cannot contain Termux or an Ubuntu. The reactor APK's embedded Python has no real shell. So the phone terminal is:
Termux (installed from F-Droid) runs `termux/setup_terminal.sh`, which installs proot-distro Ubuntu and a PTY websocket
server bound to 127.0.0.1:8765 that needs your token. The `/terminal` page in the app connects to it.

1. In Termux, get this repo (or just `termux/` and `lumenis_reactor_core/pty_terminal.py`) and run `bash termux/setup_terminal.sh`.
2. `bash termux/setup_terminal.sh start`. Note the token it printed on install (stored in `~/.one2lv_terminal/terminal.env`).
3. In the app open Terminal page, mode "Termux server", paste the token, Connect.
4. Keep Termux alive: `termux-wake-lock` (start does it), and turn off battery optimisation for Termux.

Optional "Start Termux server" button (in the reactor APK's Terminal page; the page hides it if the APK has no bridge):
- In Termux: `echo "allow-external-apps=true" >> ~/.termux/termux.properties`, then fully restart Termux.
- Run the setup script once (it installs `~/.one2lv_terminal/ctl.sh`, which the button runs with `start`).
- The first tap asks Android for the Termux "run commands" permission; tap the button again after allowing it.
- If it does nothing, start the server by hand in Termux: `bash ~/.one2lv_terminal/ctl.sh start`.

On the reactor host (a PC/VM): set `ONE2LV_TERMINAL=1` and `ONE2LV_TERMINAL_TOKEN=<secret>` in the reactor's environment, restart, open `/terminal`, mode "This reactor". It runs on the machine hosting the reactor. Off by default.
