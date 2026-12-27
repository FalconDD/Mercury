# Mercury on Windows with WSL2

This preview runs inside Linux on Windows. Run Control Room, Mercury and the
MCP client in the same WSL2 distribution under the same Linux user. The
native Windows Control Room app can be tested separately.

1. Install WSL2 with Ubuntu 24.04. In Ubuntu install Python, venv, Git,
   Node.js and npm. For native agents install Bubblewrap. Use a distribution
   with systemd enabled for durable jobs.
2. Download the Control Room **Linux** release bundle and the Mercury
   Windows WSL2 zip into Windows Downloads. Extract the zip there.
3. Open Ubuntu. Use the actual Downloads path and extracted folder below.
   Keep both installations in the Linux filesystem.

```sh
mkdir -p ~/apps
cd ~/apps
downloads=/mnt/c/Users/YOUR_NAME/Downloads
tar xzf "$downloads/control-room-v0.7.0.tar.gz"
cp -r "$downloads/mercury-v0.1.0-windows-wsl2/mercury" ./mercury
cd control-room
./setup.sh
./run.sh
```

4. Follow Control Room's pairing instructions in your Windows browser.
   Configure Vesta's personal host and confirm browser chat works. In another
   Ubuntu terminal, go to `~/apps/mercury` and follow README.md using
   `export MERCURY_CONTROL_ROOM_ROOT="$HOME/apps/control-room"`.
   Control Room 0.7.0 already includes the dashboard extension, so skip
   dashboard/install.py for this version.
5. Connect a CLI running in Ubuntu. The generated MCP command uses Linux paths.
   Test recall with a non-sensitive topic and report your WSL version and client.
