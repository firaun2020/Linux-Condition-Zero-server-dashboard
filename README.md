# Condition Zero server dashboard

A local web control panel for a Linux Counter-Strike: Condition Zero dedicated server. Start and stop HLDS, switch maps, edit rules, or send console commands from your browser.

## Quick start

1. **Install the Linux game server.** Its installation folder should contain `hlds_run`, `hlds_linux`, and `czero/maps/`. Keep the game in its installation folder. This repository contains only the dashboard.
2. **Download or clone this repository.** Open a terminal in its folder. You need Python 3.10+ with venv support (on Debian/Mint/Ubuntu: `sudo apt install python3-venv`).
3. **Run the launcher:** `./run.sh`. If you downloaded a ZIP, run `chmod +x run.sh` first. The launcher installs its Python dependencies on first use and opens [the dashboard](http://127.0.0.1:8090) on your desktop.
4. **Start playing.** In **Main**, choose a map and click **Start game server**. To switch maps during play, select another map and click **Change map now**.

The launcher checks the default Steam Half-Life installation. For a custom Steam library, launch with `HLDS_RUN="/path/to/Half-Life/hlds_run" ./run.sh`.

![Main tab with map selection and server controls](docs/screenshots/main.png)

## Change rules or stop

- **Configure → Apply and save rules** updates the running game and saves settings for later. Round and freeze timers take effect at the next round. Starting money applies to new players or a fresh match.
- **Console** shows game output and accepts server commands. **server.cfg** edits the file in your game installation.
- **Stop this server** stops the selected launcher and engine. **Ctrl+C** in the launcher terminal closes the dashboard and its managed game. Running the launcher again replaces the previous dashboard session.

![Configure tab with round timers, money, and team rules](docs/screenshots/configure.png)
