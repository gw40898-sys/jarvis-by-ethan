import Foundation
import Combine
import AVFoundation

/// What the main screen shows under the orb.
enum JarvisState: Equatable {
    case offline
    case idle
    case thinking
    case speaking
}

/// Talks to the JARVIS server on the Mac: one WebSocket for voice, plus the
/// local Whisper endpoint for turning a recorded clip into text.
///
/// All methods and callbacks run on the main thread. The WebSocket session and
/// the audio players are both created with the main queue as their callback
/// queue.
final class JarvisClient: NSObject, ObservableObject, URLSessionDelegate {
    @Published var serverURLString: String
    @Published private(set) var connected = false
    @Published private(set) var state: JarvisState = .offline
    @Published private(set) var isRecording = false
    @Published private(set) var isTranscribing = false
    @Published private(set) var notice = ""
    @Published private(set) var lastUserText = ""
    @Published private(set) var replyText = ""
    @Published private(set) var errorText: String?

    /// Bearer token from the Mac: `<jarvis repo>/data/jarvis/tool-token`.
    private(set) var token: String

    private let player = AudioQueue()
    private let recorder = VoiceRecorder()
    private var socket: URLSessionWebSocketTask?
    private var shouldRun = false
    private var reconnectAttempt = 0
    private var reconnectWork: DispatchWorkItem?
    private var errorClearWork: DispatchWorkItem?
    private var pressActive = false
    private var waitingForPermission = false

    private lazy var urlSession: URLSession = {
        let config = URLSessionConfiguration.default
        config.timeoutIntervalForRequest = 20
        config.timeoutIntervalForResource = 300
        return URLSession(configuration: config, delegate: self, delegateQueue: OperationQueue.main)
    }()

    override init() {
        let defaults = UserDefaults.standard
        serverURLString = defaults.string(forKey: "jarvis.serverURL") ?? ""
        token = defaults.string(forKey: "jarvis.token") ?? ""
        super.init()
        player.onPlayed = { [weak self] utt, idx in
            self?.send(["type": "played", "utt": utt, "idx": idx])
        }
    }

    var originLabel: String {
        originString() ?? "the Mac"
    }

    // MARK: - Settings

    func saveSettings(serverURL: String, token: String) {
        let cleanAddress = serverURL.trimmingCharacters(in: .whitespacesAndNewlines)
        let cleanToken = token.trimmingCharacters(in: .whitespacesAndNewlines)
        serverURLString = cleanAddress
        self.token = cleanToken
        let defaults = UserDefaults.standard
        defaults.set(cleanAddress, forKey: "jarvis.serverURL")
        defaults.set(cleanToken, forKey: "jarvis.token")
        connect()
    }

    // MARK: - URLs and auth

    private func baseURL() -> URL? {
        var raw = serverURLString.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !raw.isEmpty else { return nil }
        if !raw.contains("://") { raw = "https://" + raw }
        guard let url = URL(string: raw),
              let scheme = url.scheme?.lowercased(),
              scheme == "http" || scheme == "https",
              let host = url.host,
              !host.isEmpty else { return nil }
        return url
    }

    /// scheme://host[:port] — the same text JARVIS_ALLOWED_ORIGINS holds.
    private func originString() -> String? {
        guard let base = baseURL(),
              var comps = URLComponents(url: base, resolvingAgainstBaseURL: false) else { return nil }
        comps.path = ""
        comps.query = nil
        comps.fragment = nil
        comps.user = nil
        comps.password = nil
        guard var text = comps.string else { return nil }
        while text.hasSuffix("/") { text.removeLast() }
        return text
    }

    private func websocketURL() -> URL? {
        guard let base = baseURL(),
              var comps = URLComponents(url: base, resolvingAgainstBaseURL: false) else { return nil }
        comps.scheme = (base.scheme?.lowercased() == "https") ? "wss" : "ws"
        comps.path = "/ws/voice"
        comps.query = nil
        comps.fragment = nil
        return comps.url
    }

    private func apiURL(path: String) -> URL? {
        guard let base = baseURL(),
              var comps = URLComponents(url: base, resolvingAgainstBaseURL: false) else { return nil }
        comps.path = path
        comps.query = nil
        comps.fragment = nil
        return comps.url
    }

    /// JARVIS admits a caller that carries its Origin or its tool token, so
    /// the app sends both.
    private func authorizedRequest(url: URL) -> URLRequest {
        var request = URLRequest(url: url)
        if let origin = originString() {
            request.setValue(origin, forHTTPHeaderField: "Origin")
        }
        if !token.isEmpty {
            request.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        }
        return request
    }

    // MARK: - Connection

    func connect() {
        shouldRun = true
        reconnectAttempt = 0
        reconnectWork?.cancel()
        reconnectWork = nil
        openSocket()
    }

    func disconnect() {
        shouldRun = false
        reconnectWork?.cancel()
        reconnectWork = nil
        socket?.cancel(with: .goingAway, reason: nil)
        socket = nil
        connected = false
        state = .offline
        player.stopAll()
    }

    /// Back from the background: retry at once instead of waiting on backoff.
    func reconnectIfNeeded() {
        guard shouldRun, !connected, reconnectWork == nil else { return }
        reconnectAttempt = 0
        openSocket()
    }

    private func openSocket() {
        socket?.cancel(with: .goingAway, reason: nil)
        socket = nil
        player.stopAll()
        guard shouldRun else { return }
        guard let wsURL = websocketURL() else {
            connected = false
            state = .offline
            showError("Set the JARVIS address in Settings.")
            return
        }
        let task = urlSession.webSocketTask(with: authorizedRequest(url: wsURL))
        socket = task
        task.resume()
        receiveNext(on: task)
    }

    private func receiveNext(on task: URLSessionWebSocketTask) {
        task.receive { [weak self] result in
            DispatchQueue.main.async {
                guard let self, self.socket === task else { return }
                switch result {
                case .success(let message):
                    switch message {
                    case .string(let text):
                        self.handle(text)
                    case .data(let data):
                        if let text = String(data: data, encoding: .utf8) {
                            self.handle(text)
                        }
                    @unknown default:
                        break
                    }
                    self.receiveNext(on: task)
                case .failure:
                    self.connectionLost(task)
                }
            }
        }
    }

    private func connectionLost(_ task: URLSessionWebSocketTask) {
        guard socket === task else { return }
        socket = nil
        connected = false
        state = .offline
        isRecording = false
        pressActive = false
        recorder.cancel()
        player.stopAll()
        if reconnectAttempt == 0 {
            let where_ = originString() ?? serverURLString
            showError("Cannot reach JARVIS at \(where_). Check that the Mac is on, JARVIS is running, the address is right, and the token is valid.")
        }
        scheduleReconnect()
    }

    private func scheduleReconnect() {
        guard shouldRun, reconnectWork == nil else { return }
        let delay = min(pow(2.0, Double(reconnectAttempt)), 15.0)
        reconnectAttempt += 1
        let work = DispatchWorkItem { [weak self] in
            guard let self else { return }
            self.reconnectWork = nil
            if self.shouldRun { self.openSocket() }
        }
        reconnectWork = work
        DispatchQueue.main.asyncAfter(deadline: .now() + delay, execute: work)
    }

    // MARK: - Sending

    private func send(_ object: [String: Any]) {
        guard let socket,
              let data = try? JSONSerialization.data(withJSONObject: object),
              let text = String(data: data, encoding: .utf8) else { return }
        socket.send(.string(text)) { [weak self] error in
            if let error {
                DispatchQueue.main.async {
                    self?.showError("Could not send: \(error.localizedDescription)")
                }
            }
        }
    }

    func sendText(_ text: String) {
        guard connected else {
            showError("Not connected to JARVIS.")
            return
        }
        lastUserText = text
        replyText = ""
        notice = ""
        state = .thinking
        send(["type": "transcript", "text": text, "isFinal": true])
    }

    func hush() {
        player.stopAll()
        send(["type": "hush"])
        if connected { state = .idle }
    }

    // MARK: - Incoming messages

    private func markConnected() {
        if !connected {
            connected = true
            reconnectAttempt = 0
            state = .idle
            errorText = nil
        }
    }

    private func handle(_ text: String) {
        guard let data = text.data(using: .utf8),
              let raw = try? JSONSerialization.jsonObject(with: data),
              let msg = raw as? [String: Any],
              let type = msg["type"] as? String else { return }

        switch type {
        case "config":
            markConnected()

        case "audio":
            markConnected()
            let utt = (msg["utt"] as? NSNumber)?.intValue ?? 0
            let idx = (msg["idx"] as? NSNumber)?.intValue ?? 0
            guard let encoded = msg["data"] as? String,
                  let audio = Data(base64Encoded: encoded) else {
                // Nothing to play, but acknowledge so the server's order moves on.
                send(["type": "played", "utt": utt, "idx": idx])
                return
            }
            if state != .speaking { state = .speaking }
            if let chunk = msg["text"] as? String, !chunk.isEmpty {
                replyText = replyText.isEmpty ? chunk : replyText + " " + chunk
            }
            player.enqueue(data: audio, utt: utt, idx: idx)

        case "stop":
            player.stopAll()
            if connected { state = .idle }

        case "drop_queued":
            player.dropQueued()

        case "status":
            markConnected()
            switch msg["state"] as? String {
            case "thinking":
                state = .thinking
            case "speaking":
                state = .speaking
            case "compacting":
                state = .thinking
                notice = "Compacting context…"
            case "idle":
                state = .idle
                notice = ""
            default:
                break
            }

        case "text":
            if let chunk = msg["text"] as? String, !chunk.isEmpty {
                notice = chunk
                replyText = chunk
            }

        case "notice":
            notice = msg["text"] as? String ?? ""

        default:
            break
        }
    }

    // MARK: - Push-to-talk

    func beginRecording() {
        guard connected else {
            showError("Not connected to JARVIS.")
            return
        }
        if isTranscribing {
            showError("Still sending the last clip.")
            return
        }
        if isRecording || waitingForPermission { return }
        pressActive = true
        waitingForPermission = true
        recorder.requestPermission { [weak self] granted in
            guard let self else { return }
            self.waitingForPermission = false
            guard self.pressActive else { return }
            guard granted else {
                self.pressActive = false
                self.showError("Microphone access is off. Allow it in the Settings app for JARVIS.")
                return
            }
            if self.state == .speaking { self.hush() }
            do {
                try self.recorder.start()
                self.isRecording = true
            } catch {
                self.pressActive = false
                self.showError("Could not start the microphone: \(error.localizedDescription)")
            }
        }
    }

    func endRecording() {
        pressActive = false
        guard isRecording else { return }
        isRecording = false
        guard let wav = recorder.stop(), wav.count > 8000 else {
            showError("Too short. Hold the button and speak.")
            return
        }
        transcribe(wav: wav)
    }

    private func transcribe(wav: Data) {
        guard let url = apiURL(path: "/api/transcribe") else {
            showError("Set the JARVIS address in Settings.")
            return
        }
        var request = authorizedRequest(url: url)
        request.httpMethod = "POST"
        request.setValue("audio/wav", forHTTPHeaderField: "Content-Type")
        request.httpBody = wav
        request.timeoutInterval = 180
        isTranscribing = true
        urlSession.dataTask(with: request) { [weak self] data, response, error in
            DispatchQueue.main.async {
                guard let self else { return }
                self.isTranscribing = false
                if let error {
                    self.showError("Speech to text failed: \(error.localizedDescription)")
                    return
                }
                let status = (response as? HTTPURLResponse)?.statusCode ?? 0
                var body: [String: Any] = [:]
                if let data,
                   let raw = try? JSONSerialization.jsonObject(with: data),
                   let parsed = raw as? [String: Any] {
                    body = parsed
                }
                if status != 200 {
                    let reason = body["error"] as? String ?? "Speech to text failed (HTTP \(status))."
                    self.showError(reason)
                    return
                }
                let text = (body["text"] as? String ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
                if text.isEmpty {
                    self.showError("I did not catch that. Try again.")
                    return
                }
                self.sendText(text)
            }
        }.resume()
    }

    // MARK: - Errors

    func showError(_ message: String) {
        errorText = message
        errorClearWork?.cancel()
        let work = DispatchWorkItem { [weak self] in self?.errorText = nil }
        errorClearWork = work
        DispatchQueue.main.asyncAfter(deadline: .now() + 6, execute: work)
    }

    // MARK: - URLSessionDelegate

    /// The Mac's certificate is self-signed, so accept it for the one host the
    /// user configured. Every other host goes through normal trust checks.
    func urlSession(_ session: URLSession,
                    didReceive challenge: URLAuthenticationChallenge,
                    completionHandler: @escaping (URLSession.AuthChallengeDisposition, URLCredential?) -> Void) {
        guard challenge.protectionSpace.authenticationMethod == NSURLAuthenticationMethodServerTrust,
              let trust = challenge.protectionSpace.serverTrust,
              let expectedHost = baseURL()?.host,
              challenge.protectionSpace.host.caseInsensitiveCompare(expectedHost) == .orderedSame else {
            completionHandler(.performDefaultHandling, nil)
            return
        }
        completionHandler(.useCredential, URLCredential(trust: trust))
    }
}
