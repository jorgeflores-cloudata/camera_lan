# LAN Camera

Current version **1.8.1**. See the [changelog](CHANGELOG.md).

Connect two devices to the same local network. Run **Share** on the Windows 11 device with the camera and **View** on the other device.

## Set up both devices

1. Extract the project folder on both devices.
2. Use standard 64-bit Python 3.12 to 3.15 for Windows with Tcl/Tk.
3. Open the **Launchers** folder and run **Setup.cmd** on each device to download dependencies. Run it again when updating a previously prepared copy. Video travels over the LAN.

If **Setup.cmd** reports a Tcl/Tk problem, run `py -3 -m tkinter` to check for the demo window. If your installation has only the `python` command, run `python -m tkinter`.

## Tray PIN

Enter the PIN when choosing **Open**, **Close connection**, or **Exit** from the icon by the Windows clock. The initial PIN is `0000`. Use **Change PIN** in the **Share** window to set a new PIN with 4 to 12 digits.

## Share and view

1. On the device with the camera, run **Launchers\Compartir.cmd**. Choose its local IPv4 address and port. `ipconfig` shows the address. The default port is `8443`.
2. Click **Enable LAN sharing** to start the local preview and allow devices on the LAN to connect. If Windows shows a firewall prompt, allow access on the private network you are using.
3. On the other device, run **Launchers\Ver.cmd**. Enter the host's IPv4 address and port, then click **Connect**. **Find cameras** can fill the address and port for you.
4. If the host enabled viewer controls, the viewer can pause, resume, and adjust quality and frame rate within local limits. Use **Disconnect** in the viewer to end its session. The host stays available for another viewer.

The host starts with **Maximum** quality, **30 FPS**, and **Allow the viewer to pause and adjust quality and frame rate** selected. The Viewer also starts at **Maximum / 30 FPS**. You can change these settings before enabling sharing or connecting.

The Viewer saves the IP address and port of the ten most recent successful connections on this device. Choose one from **Recent connections**, then click **Connect**. Connections with a previously saved camera identity also appear when the history is first created.

**Minimize to tray** and the Windows minimize button hide the window and leave the blue network icon by the clock. The camera, new connections, an active stream, discovery, and viewer controls continue in the background. Choose **Open** to restore the window. An amber dot indicates that the camera is on or starting. Hover over the icon to see the version number.

Choose **Close connection** in the host window or on the tray icon to stop the camera, disconnect the viewer, and release the port. The title-bar **X** or locking Windows turns off the camera and ends an active session. If the camera was waiting for a viewer, click **Resume camera** after returning.

Use **Close host app** in the Viewer to exit LAN Camera on the host, including when it is minimized to the tray. This option is available during any active connection to an updated host, with no extra setting or PIN prompt. It stops the camera and discovery, releases the port, and leaves the host computer running. Start LAN Camera again on that computer to reconnect. The Viewer stays open and finishes any active recording. Update both devices to use remote exit; older versions can still stream video.

LAN Camera runs once per Windows session. To switch modes or load an update, choose **Exit** on the tray icon before starting it again. **Share.cmd** and **View.cmd** are also available in the project root.

Live video travels over encrypted TLS to one viewer at a time. A session can last up to 30 minutes.

After the first connection, the viewer remembers the camera's identity for that IP address and port. If it changes, the viewer blocks the connection and explains the change. After verifying an expected change, click **Forget identity** and connect again.

The host allows up to five connection attempts per minute. If you reach the limit, wait a minute before trying again.

If the host cannot open the camera, go to **Settings → Privacy & security → Camera** and allow desktop apps to access it. Discovery uses IPv4 multicast over UDP port `55443`. If your network blocks multicast, connect using the host's IPv4 address and port. Guest networks may prevent devices from reaching each other.

## Maximum quality on the LAN

Before enabling sharing, choose **Maximum** under **Maximum quality** on the host and set the desired **Maximum frame rate (FPS)**, up to **30**. Maximum requests up to **3840×2160 (4K)** with JPEG quality 95. If the camera cannot provide that mode, the app tries lower resolutions and uses the available image without enlarging it. The actual frame rate depends on the camera, encoding speed, and network.

The Viewer also offers **Maximum** and up to **30 FPS**. Enable viewer controls on the host if you want the Viewer to change these settings. The host's limits always apply.

| Quality | Image bounds | JPEG quality |
| --- | --- | --- |
| Low | 426×240 | 55 |
| Medium | 640×360 | 70 |
| High | 960×540 | 82 |
| Maximum | 3840×2160 | 95 |

Update both devices for Maximum and 30 FPS. Connections to older versions retain High/15 FPS limits. MP4 recordings preserve the displayed resolution and framing at a 30 FPS output rate.

## Zoom in the Viewer

Use the mouse wheel over the video or the **+** and **−** buttons to zoom from 100% to 400%. Drag the video when zoomed in to move the view. Click **Reset zoom** to return to the full frame.

## Record in the Viewer

1. Connect to the camera and wait for live video.
2. Click **Start recording** and choose where to save the MP4 on the device running the Viewer.
3. Click **Stop recording** to finish. Disconnecting or closing the Viewer also saves the recording.

The file uses the zoom and framing shown in the Viewer. Recording resumes when live video returns after a pause.

## Build a Windows executable

After setup, run **Build.cmd** on 64-bit Windows 11. The output is `dist\CamaraLAN.exe`. Open it to choose **Share camera** or **View and control**.
