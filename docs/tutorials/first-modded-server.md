# Your first modded server

In this lesson you install Lectern, create a Fabric server, add a mod and watch it load. You need a
computer with Docker (or Podman) and the Compose plugin, an internet connection, about 3 GB of free
memory, and, to join at the end, Minecraft: Java Edition on the same computer. You never have to
install Java or touch a configuration file.

## 1. Start Lectern

Get the repository and start it:

```bash
git clone https://github.com/kernelcoffee/Lectern.git
cd Lectern
docker compose up -d
```

Open <http://localhost:8000>. You see the **Dashboard** and "Welcome to Lectern!", because there are no
servers yet.

## 2. Create a Fabric server

1. Click **New server**.
2. In **Server name**, type `My first server`.
3. In **Server type**, choose **Fabric (mod loader)**. A **Fabric loader build** field appears,
already filled in.
4. In **Minecraft version**, choose **1.20.1**.
5. Leave everything else as it is and click **Build server**.

You are back on the dashboard. The new row shows the installation: Lectern is downloading Java and the
Fabric server, which can take a few minutes. When the status says **stopped**, the server is ready. If it
says the install failed, check your internet connection, delete the server and create it again.

## 3. Accept the EULA

1. Click **My first server** in the table.
2. Read the Minecraft EULA it links to, then click **Accept EULA**.

The notice disappears and the **Start** button becomes available.

## 4. Add a mod

Fabric API is the library most Fabric mods need, so it makes a good first mod.

1. Open the **Mods** tab. It says "No mods installed yet".
2. Click **Add mods** and type `fabric api` in the search box.
3. On the **Fabric API** row, click **Install**. The button changes to **Installed**.
4. Close the window. Fabric API is in the list.

## 5. Start the server

1. Click **Start**, then open the **Console** tab.
2. Watch the lines scroll by. Near the beginning Fabric lists what it loaded, with a line for `fabric-api`:
   that is your mod.
3. Wait for a line containing `Done`. The status is now **running**.

The first start takes a minute or two, because Minecraft generates a world.

## 6. Let yourself in

The server only accepts players you have listed, so add yourself.

1. Click **Players** in the sidebar, type your Minecraft username and click **Add player**.
2. Go back to **My first server** and open its **Players** tab.
3. Under **Whitelist**, choose your name in "add a player…" and click **Add**.

In the Minecraft launcher, start version 1.20.1. Under **Multiplayer**, add a server with the address
`localhost` and join it. You are in your own world, and Lectern shows you as online in the **Players** tab.

## 7. Stop the server

Click **Stop**. The console shows the world being saved, and the status goes back to **stopped**. Your world
is kept for the next time you press **Start**.

You now have a modded server that you can run from the browser. From here:

- [Back it up](../how-to/back-up-and-restore.md) before you experiment.
- [Keep its mods up to date](../how-to/update-mods.md).
- [Run several servers at once](../how-to/run-the-container.md#publish-more-minecraft-ports).
