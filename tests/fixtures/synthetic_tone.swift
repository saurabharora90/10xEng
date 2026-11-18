// Disposable simulator fixture: one second of quiet PCM, looped for at most two minutes.
import AVFoundation
import Foundation

let frequency = Double(CommandLine.arguments.dropFirst().first ?? "440")!
var samples = [Int16]()
for frame in 0 ..< 48000 {
    let value = Int16(sin(Double(frame) * 2 * .pi * frequency / 48000) * 327.67)
    samples.append(value)
    samples.append(value)
}

var wave = Data()
func text(_ value: String) {
    wave.append(contentsOf: value.utf8)
}

func word(_ value: UInt16) {
    var little = value.littleEndian
    withUnsafeBytes(of: &little) { wave.append(contentsOf: $0) }
}

func number(_ value: UInt32) {
    var little = value.littleEndian
    withUnsafeBytes(of: &little) { wave.append(contentsOf: $0) }
}

text("RIFF"); number(UInt32(samples.count * 2 + 36)); text("WAVEfmt ")
number(16); word(1); word(2); number(48000); number(192_000); word(4); word(16)
text("data"); number(UInt32(samples.count * 2))
samples.withUnsafeBytes { wave.append(contentsOf: $0) }
try AVAudioSession.sharedInstance().setCategory(.playback)
try AVAudioSession.sharedInstance().setActive(true)
let player = try AVAudioPlayer(data: wave)
player.numberOfLoops = -1
precondition(player.prepareToPlay() && player.play())
print("Synthetic tone started at \(frequency) Hz, pid \(ProcessInfo.processInfo.processIdentifier)")
fflush(stdout)
RunLoop.main.run(until: Date().addingTimeInterval(120))
player.stop()
