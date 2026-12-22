import Foundation
import AVFoundation

/// Plays JARVIS's audio chunks in order and reports each one as played, which
/// is what the server waits for before it sends the next.
final class AudioQueue: NSObject, AVAudioPlayerDelegate {
    var onPlayed: ((Int, Int) -> Void)?

    private struct Chunk {
        let utt: Int
        let idx: Int
        let data: Data
    }

    private var queue: [Chunk] = []
    private var current: AVAudioPlayer?
    private var playing: Chunk?

    func enqueue(data: Data, utt: Int, idx: Int) {
        queue.append(Chunk(utt: utt, idx: idx, data: data))
        if current == nil {
            playNext()
        }
    }

    /// Stop now and throw the queue away. No chunks are acknowledged.
    func stopAll() {
        queue.removeAll()
        current?.stop()
        current = nil
        playing = nil
    }

    /// Keep the chunk that is playing, drop the rest.
    func dropQueued() {
        queue.removeAll()
    }

    private func playNext() {
        configureSession()
        while !queue.isEmpty {
            let chunk = queue.removeFirst()
            do {
                let player = try AVAudioPlayer(data: chunk.data)
                player.delegate = self
                player.prepareToPlay()
                if player.play() {
                    current = player
                    playing = chunk
                    return
                }
                onPlayed?(chunk.utt, chunk.idx)
            } catch {
                // Unplayable chunk: acknowledge it so the server's order moves on.
                onPlayed?(chunk.utt, chunk.idx)
            }
        }
        current = nil
        playing = nil
    }

    private func configureSession() {
        let session = AVAudioSession.sharedInstance()
        try? session.setCategory(.playAndRecord, mode: .default, options: [.defaultToSpeaker, .allowBluetooth])
        try? session.setActive(true)
    }

    func audioPlayerDidFinishPlaying(_ player: AVAudioPlayer, successfully flag: Bool) {
        guard current === player, let chunk = playing else { return }
        onPlayed?(chunk.utt, chunk.idx)
        current = nil
        playing = nil
        playNext()
    }
}
