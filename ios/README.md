# JARVIS for iPhone

A small native iPhone app that talks to the JARVIS server on your Mac.

- Hold **Hold to talk**, speak, then release. The app records a short clip,
  sends it to the Mac's local Whisper (`/api/transcribe`), sends the text to
  JARVIS over `/ws/voice`, and plays JARVIS's answer.
- You can also type a message instead of speaking.
- **Stop** stops JARVIS while he is speaking.
- The gear button opens Settings: Mac address and access token.

JARVIS still runs on your Mac. The iPhone is a remote speaker and microphone.
The Mac must be on and JARVIS must be running.

> This app was written on a Linux machine with no Xcode, so it has **not been
> compiled yet**. If Xcode shows an error, send me the error text and I will
> fix it.

## 1. Prepare the Mac

1. Pull the latest code and install local Whisper (needed for speech to text):

   ```bash
   cd ~/jarvis && git pull && brew install whisper.cpp
   ```

   The Whisper model downloads once on first use (~148 MB). No API key.

2. Find the Mac's Wi-Fi address:

   ```bash
   ipconfig getifaddr en0
   ```

   Example result: `192.168.1.50`. Use your own number below.

3. Start JARVIS so the iPhone can reach it. Keep `JARVIS_ALLOWED_ORIGINS`
   equal to the address you will type into the app:

   ```bash
   cd ~/jarvis && source .venv/bin/activate
   JARVIS_ALLOWED_ORIGINS="https://192.168.1.50:8340" python server.py --host 0.0.0.0 --ssl
   ```

   macOS may ask whether Python can accept incoming connections. Click
   **Allow**. Your Mac and iPhone must be on the same Wi-Fi.

4. Copy the tool token. The app uses it to prove it is you:

   ```bash
   cat ~/jarvis/data/jarvis/tool-token
   ```

   If you set `JARVIS_DATA_DIR`, the file is under that folder instead.

## 2. Build the app with Xcode

1. On the Mac, open `ios/Jarvis.xcodeproj` in Xcode. (This folder is inside
   your `~/jarvis` checkout after `git pull`.)
2. Click the **Jarvis** project, then the **Jarvis** target, then
   **Signing & Capabilities**.
   - Tick **Automatically manage signing**.
   - Pick your **Team** (your Apple ID). If the list is empty: Xcode menu →
     Settings → Accounts → add your Apple ID.
   - Change **Bundle Identifier** from `com.example.jarvis` to something
     unique, like `com.yourname.jarvis`.
3. Connect the iPhone with a cable and unlock it. Tap **Trust** on the iPhone.
4. On the iPhone, turn on **Developer Mode** when asked (Settings → Privacy &
   Security → Developer Mode → on, then restart the iPhone). This setting
   appears only after the iPhone is connected to Xcode.
5. In Xcode, pick your iPhone at the top, then press **Run** (▶).
6. First launch: the iPhone may block the app until you trust the developer.
   Open Settings → General → VPN & Device Management → your Apple ID → Trust.
   Then open JARVIS again.

A free Apple ID works. The app stops working after 7 days, and you run step 5
again to renew it.

## 3. Connect the app

1. Open JARVIS on the iPhone. Settings opens on the first launch.
2. **Mac address**: type the address from step 1.3, for example
   `https://192.168.1.50:8340`.
3. **Access token**: paste the token from step 1.4.
4. Tap **Save and connect**.
5. Allow the two iPhone prompts: **Local Network** and **Microphone**.
6. The orb turns blue when the app is connected. Hold **Hold to talk**.

## Away from home: Tailscale

1. Install Tailscale on the Mac and the iPhone, and sign in with the same
   account.
2. Find the Mac's Tailscale address (starts with `100.`), or its MagicDNS
   name.
3. Start JARVIS with that address in `JARVIS_ALLOWED_ORIGINS`, for example
   `JARVIS_ALLOWED_ORIGINS="https://100.90.80.70:8340"`.
4. Change the address in the app's Settings to `https://100.90.80.70:8340`.

The app accepts the Mac's self-signed certificate for the one address you
configured, so no certificate install is needed on the iPhone.

## Limits

- No always-on "Hey Jarvis". You hold the button to talk.
- The app cannot listen while the iPhone is locked or in the background.
- JARVIS's Mac actions (Terminal, Chrome, screen) still act on the Mac.
- Do not open port 8340 to the internet. Use your home Wi-Fi or Tailscale.

## Files

- `Jarvis/JarvisApp.swift` — app entry point.
- `Jarvis/ContentView.swift` — main screen: orb, status, hold-to-talk, text box.
- `Jarvis/JarvisClient.swift` — WebSocket, HTTP, auth, reconnects, state.
- `Jarvis/AudioQueue.swift` — plays audio chunks in order and acks them.
- `Jarvis/VoiceRecorder.swift` — records the 16 kHz WAV clip.
- `Jarvis/SettingsView.swift` — Mac address and token.
- `Jarvis/Info.plist` — microphone and local network permission text.
