import SwiftUI

struct SettingsView: View {
    @ObservedObject var client: JarvisClient
    @Environment(\.dismiss) private var dismiss

    @State private var address = ""
    @State private var token = ""

    var body: some View {
        NavigationStack {
            Form {
                Section {
                    TextField("https://192.168.1.50:8340", text: $address)
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled()
                        .keyboardType(.URL)
                } header: {
                    Text("Mac address")
                } footer: {
                    Text("The address of the Mac that runs JARVIS, with its port (default 8340). Example: https://192.168.1.50:8340. Away from home, use the Mac's Tailscale address.")
                }

                Section {
                    SecureField("Paste the tool token", text: $token)
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled()
                } header: {
                    Text("Access token (recommended)")
                } footer: {
                    Text("On the Mac, run: cat ~/jarvis/data/jarvis/tool-token and paste the result here. Keep the token private. If the app cannot connect without it, paste it.")
                }

                Section {
                    Button("Save and connect") {
                        client.saveSettings(serverURL: address, token: token)
                        dismiss()
                    }
                    .font(.headline)
                }

                Section("How it works") {
                    Text("JARVIS runs on your Mac. The iPhone sends your voice to the Mac, and the Mac sends JARVIS's answer back as audio. The Mac must be on and JARVIS must be running.")
                        .font(.footnote)
                        .foregroundColor(.secondary)
                }
            }
            .navigationTitle("JARVIS Settings")
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button("Close") {
                        dismiss()
                    }
                }
            }
            .onAppear {
                address = client.serverURLString
                token = client.token
            }
        }
    }
}
