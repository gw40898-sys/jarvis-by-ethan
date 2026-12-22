import SwiftUI

struct ContentView: View {
    @StateObject private var client = JarvisClient()
    @Environment(\.scenePhase) private var scenePhase

    @State private var showSettings = false
    @State private var typed = ""

    var body: some View {
        ZStack {
            LinearGradient(
                colors: [
                    Color(red: 0.04, green: 0.07, blue: 0.14),
                    Color(red: 0.07, green: 0.12, blue: 0.22)
                ],
                startPoint: .top,
                endPoint: .bottom
            )
            .ignoresSafeArea()

            VStack(spacing: 14) {
                topBar

                Spacer(minLength: 8)

                orb

                Text(statusLabel)
                    .font(.system(size: 17, weight: .semibold, design: .rounded))
                    .foregroundColor(.white)

                if !client.notice.isEmpty {
                    Text(client.notice)
                        .font(.system(size: 14))
                        .foregroundColor(Color(white: 0.75))
                        .multilineTextAlignment(.center)
                        .padding(.horizontal)
                }

                if let error = client.errorText {
                    Text(error)
                        .font(.system(size: 13))
                        .foregroundColor(Color(red: 1.0, green: 0.55, blue: 0.5))
                        .multilineTextAlignment(.center)
                        .padding(.horizontal)
                }

                Spacer(minLength: 8)

                conversation
                    .frame(maxWidth: .infinity, alignment: .leading)

                if client.state == .speaking {
                    Button("Stop") {
                        client.hush()
                    }
                    .font(.system(size: 15, weight: .semibold))
                    .foregroundColor(.white)
                    .padding(.horizontal, 22)
                    .padding(.vertical, 10)
                    .background(Color.white.opacity(0.12))
                    .clipShape(Capsule())
                }

                talkButton

                inputRow
            }
            .padding(.horizontal, 20)
            .padding(.top, 8)
            .padding(.bottom, 12)
        }
        .preferredColorScheme(.dark)
        .sheet(isPresented: $showSettings) {
            SettingsView(client: client)
        }
        .onAppear {
            if client.serverURLString.isEmpty {
                showSettings = true
            } else {
                client.connect()
            }
        }
        .onChange(of: scenePhase) { phase in
            if phase == .active {
                client.reconnectIfNeeded()
            }
        }
    }

    // MARK: - Pieces

    private var topBar: some View {
        HStack {
            VStack(alignment: .leading, spacing: 2) {
                Text("JARVIS")
                    .font(.system(size: 22, weight: .heavy, design: .rounded))
                    .foregroundColor(.white)
                    .kerning(2)
                Text(client.connected ? "Connected to \(client.originLabel)" : "Not connected")
                    .font(.system(size: 12))
                    .foregroundColor(Color(white: 0.65))
                    .lineLimit(1)
            }
            Spacer()
            Button {
                showSettings = true
            } label: {
                Image(systemName: "gearshape")
                    .font(.system(size: 20))
                    .foregroundColor(.white)
                    .padding(10)
                    .background(Color.white.opacity(0.1))
                    .clipShape(Circle())
            }
            .accessibilityLabel("Settings")
        }
    }

    private var orb: some View {
        ZStack {
            Circle()
                .fill(Color.black.opacity(0.35))
                .frame(width: 250, height: 250)
            Circle()
                .fill(
                    RadialGradient(
                        colors: orbColors,
                        center: .center,
                        startRadius: 6,
                        endRadius: 120
                    )
                )
                .frame(
                    width: client.state == .speaking ? 220 : 200,
                    height: client.state == .speaking ? 220 : 200
                )
                .shadow(color: orbColors[0].opacity(0.65), radius: 36)
                .animation(.easeInOut(duration: 0.35), value: client.state)
        }
    }

    private var orbColors: [Color] {
        switch client.state {
        case .offline:
            return [Color(white: 0.35), Color(white: 0.18)]
        case .idle:
            return [Color(red: 0.25, green: 0.6, blue: 1.0), Color(red: 0.05, green: 0.2, blue: 0.5)]
        case .thinking:
            return [Color(red: 1.0, green: 0.72, blue: 0.25), Color(red: 0.5, green: 0.25, blue: 0.05)]
        case .speaking:
            return [Color(red: 0.3, green: 0.95, blue: 0.85), Color(red: 0.05, green: 0.4, blue: 0.45)]
        }
    }

    private var statusLabel: String {
        if client.isTranscribing { return "Turning your voice into text…" }
        if client.isRecording { return "Listening… release to send" }
        if !client.connected { return "Not connected" }
        switch client.state {
        case .idle:
            return "Ready"
        case .thinking:
            return "Thinking…"
        case .speaking:
            return "Speaking…"
        case .offline:
            return "Not connected"
        }
    }

    @ViewBuilder
    private var conversation: some View {
        VStack(alignment: .leading, spacing: 6) {
            if !client.lastUserText.isEmpty {
                Text("You: \(client.lastUserText)")
                    .font(.system(size: 13))
                    .foregroundColor(Color(white: 0.7))
                    .lineLimit(2)
            }
            if !client.replyText.isEmpty {
                Text("JARVIS: \(client.replyText)")
                    .font(.system(size: 13))
                    .foregroundColor(Color(white: 0.9))
                    .lineLimit(4)
            }
        }
    }

    private var talkButton: some View {
        Text(client.isRecording ? "Release to send" : "Hold to talk")
            .font(.system(size: 18, weight: .bold, design: .rounded))
            .foregroundColor(.white)
            .frame(maxWidth: .infinity)
            .frame(height: 64)
            .background(
                LinearGradient(
                    colors: client.isRecording
                        ? [Color(red: 0.9, green: 0.25, blue: 0.25), Color(red: 0.6, green: 0.1, blue: 0.1)]
                        : [Color(red: 0.2, green: 0.5, blue: 0.95), Color(red: 0.1, green: 0.3, blue: 0.75)],
                    startPoint: .top,
                    endPoint: .bottom
                )
            )
            .clipShape(Capsule())
            .opacity(client.connected ? 1.0 : 0.45)
            .scaleEffect(client.isRecording ? 1.04 : 1.0)
            .animation(.easeInOut(duration: 0.15), value: client.isRecording)
            .gesture(
                DragGesture(minimumDistance: 0)
                    .onChanged { _ in
                        if client.connected && !client.isRecording && !client.isTranscribing {
                            client.beginRecording()
                        }
                    }
                    .onEnded { _ in
                        client.endRecording()
                    }
            )
            .accessibilityLabel("Hold to talk")
    }

    private var inputRow: some View {
        HStack(spacing: 10) {
            TextField("Type a message", text: $typed)
                .textFieldStyle(.plain)
                .foregroundColor(.white)
                .padding(.horizontal, 14)
                .frame(height: 44)
                .background(Color.white.opacity(0.1))
                .clipShape(Capsule())
                .autocorrectionDisabled()
                .submitLabel(.send)
                .onSubmit {
                    sendTyped()
                }
            Button {
                sendTyped()
            } label: {
                Image(systemName: "arrow.up")
                    .font(.system(size: 17, weight: .bold))
                    .foregroundColor(.white)
                    .frame(width: 44, height: 44)
                    .background(Color.blue.opacity(0.7))
                    .clipShape(Circle())
            }
            .disabled(!client.connected || typed.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
            .accessibilityLabel("Send")
        }
    }

    private func sendTyped() {
        let text = typed.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !text.isEmpty else { return }
        typed = ""
        client.sendText(text)
    }
}
