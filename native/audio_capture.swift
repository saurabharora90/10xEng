// Device-scoped Core Audio capture. stdout is bounded length-prefixed PCM packets;
// stderr contains diagnostics only. Never capture a global mix or restore by bundle ID.
import CoreAudio
import Darwin
import Foundation

let version = "mobile-dev-audio 1"

func fail(_ message: String) -> Never {
    FileHandle.standardError.write(Data((message + "\n").utf8))
    exit(1)
}

func checked(_ status: OSStatus, _ step: String) {
    if status != noErr { fail("Audio capture failed at \(step): \(status)") }
}

func address(_ selector: AudioObjectPropertySelector) -> AudioObjectPropertyAddress {
    AudioObjectPropertyAddress(mSelector: selector, mScope: kAudioObjectPropertyScopeGlobal,
                               mElement: kAudioObjectPropertyElementMain)
}

struct ProcessIdentity: Equatable {
    let pid: pid_t
    let parent: pid_t
    let seconds: UInt64
    let microseconds: UInt64

    init?(_ pid: pid_t) {
        var info = proc_bsdinfo()
        let count = Int32(MemoryLayout<proc_bsdinfo>.size)
        guard proc_pidinfo(pid, PROC_PIDTBSDINFO, 0, &info, count) == count else { return nil }
        self.pid = pid
        parent = pid_t(info.pbi_ppid)
        seconds = info.pbi_start_tvsec
        microseconds = info.pbi_start_tvusec
    }

    var stillAlive: Bool {
        ProcessIdentity(pid) == self
    }
}

func simulatorEnvironment(_ pid: pid_t) -> String? {
    var mib = [CTL_KERN, KERN_PROCARGS2, pid]
    var size = 0
    guard sysctl(&mib, 3, nil, &size, nil, 0) == 0, size > 4, size <= 4_194_304 else {
        return nil
    }
    var bytes = [UInt8](repeating: 0, count: size)
    guard sysctl(&mib, 3, &bytes, &size, nil, 0) == 0 else { return nil }
    guard size > 4 else { return nil }
    bytes = Array(bytes.prefix(size))
    let argc = bytes.withUnsafeBytes { $0.loadUnaligned(as: Int32.self) }
    guard argc > 0, argc < 65536 else { return nil }
    var offset = 4
    func string() -> String? {
        guard offset < bytes.count, let end = bytes[offset...].firstIndex(of: 0) else { return nil }
        let value = String(bytes: bytes[offset ..< end], encoding: .utf8)
        offset = end + 1
        return value
    }
    guard string() != nil else { return nil } // executable pathname
    while offset < bytes.count, bytes[offset] == 0 {
        offset += 1
    }
    for _ in 0 ..< argc {
        guard string() != nil else { return nil }
    }
    while let entry = string(), !entry.isEmpty {
        if entry.hasPrefix("SIMULATOR_UDID=") { return String(entry.dropFirst(15)) }
    }
    return nil
}

func launchManager(_ simulator: String) -> ProcessIdentity {
    let command = Process()
    let output = Pipe()
    command.executableURL = URL(fileURLWithPath: "/usr/bin/xcrun")
    command.arguments = ["simctl", "spawn", simulator, "launchctl", "managerpid"]
    command.standardOutput = output
    command.standardError = FileHandle.nullDevice
    do { try command.run() } catch { fail("Cannot inspect assigned simulator launch manager") }
    let deadline = Date().addingTimeInterval(10)
    while command.isRunning && Date() < deadline {
        Thread.sleep(forTimeInterval: 0.02)
    }
    if command.isRunning {
        command.terminate()
        if command.isRunning { kill(command.processIdentifier, SIGKILL) }
        fail("Assigned simulator launch manager lookup timed out")
    }
    let text = String(data: output.fileHandleForReading.readDataToEndOfFile(), encoding: .utf8) ?? ""
    guard command.terminationStatus == 0,
          let pid = pid_t(text.trimmingCharacters(in: .whitespacesAndNewlines)), pid > 1,
          let identity = ProcessIdentity(pid)
    else {
        fail("Assigned simulator is unavailable")
    }
    return identity
}

func sources(_ simulator: String, manager: ProcessIdentity) -> [ProcessIdentity] {
    guard manager.stillAlive else { fail("Assigned simulator launch manager changed") }
    var property = address(kAudioHardwarePropertyProcessObjectList)
    var size: UInt32 = 0
    let system = AudioObjectID(kAudioObjectSystemObject)
    checked(AudioObjectGetPropertyDataSize(system, &property, 0, nil, &size), "source inventory")
    guard size <= 1_048_576 else { fail("Audio source inventory exceeds limit") }
    if size == 0 { return [] }
    var objects = [AudioObjectID](repeating: 0, count: Int(size) / 4)
    let status = objects.withUnsafeMutableBytes {
        AudioObjectGetPropertyData(system, &property, 0, nil, &size, $0.baseAddress!)
    }
    checked(status, "source inventory")
    var result: [ProcessIdentity] = []
    for object in objects {
        var pid: pid_t = 0
        var bytes = UInt32(MemoryLayout<pid_t>.size)
        var property = address(kAudioProcessPropertyPID)
        guard AudioObjectGetPropertyData(object, &property, 0, nil, &bytes, &pid) == noErr,
              let identity = ProcessIdentity(pid), identity.parent == manager.pid,
              simulatorEnvironment(pid) == simulator, identity.stillAlive else { continue }
        result.append(identity)
    }
    guard result.count <= 64 else { fail("Assigned simulator has too many audio sources") }
    return result.sorted { $0.pid < $1.pid }
}

final class Output {
    private let lock = NSLock()
    private let queue = DispatchQueue(label: "dev.tenxeng.10xEng.audio-output")
    private var pending = 0

    func send(_ packet: Data) {
        guard !packet.isEmpty, packet.count <= 131_072 else { fail("Invalid audio packet size") }
        lock.lock()
        pending += packet.count + 4
        let overflow = pending > 262_144
        lock.unlock()
        if overflow { fail("Audio output backlog exceeded limit") }
        var length = UInt32(packet.count).bigEndian
        let framed = withUnsafeBytes(of: &length) { Data($0) } + packet
        queue.async {
            do { try FileHandle.standardOutput.write(contentsOf: framed) }
            catch { exit(0) } // the supervising bridge closed its pipe
            self.lock.lock()
            self.pending -= framed.count
            self.lock.unlock()
        }
    }
}

final class Capture {
    let identities: [ProcessIdentity]
    private var tap: AudioObjectID = 0
    private var aggregate: AudioObjectID = 0
    private var io: AudioDeviceIOProcID?

    init(_ identities: [ProcessIdentity], manager: ProcessIdentity, output: Output) {
        self.identities = identities
        var objects: [AudioObjectID] = []
        for identity in identities {
            guard identity.stillAlive else { fail("Audio source changed before capture") }
            var pid = identity.pid
            var object: AudioObjectID = 0
            var size = UInt32(MemoryLayout<AudioObjectID>.size)
            var property = address(kAudioHardwarePropertyTranslatePIDToProcessObject)
            checked(AudioObjectGetPropertyData(AudioObjectID(kAudioObjectSystemObject), &property,
                                               UInt32(MemoryLayout<pid_t>.size), &pid, &size, &object),
                    "PID translation")
            guard object != kAudioObjectUnknown else { fail("Audio source disappeared") }
            var actual: pid_t = 0
            var pidSize = UInt32(MemoryLayout<pid_t>.size)
            property = address(kAudioProcessPropertyPID)
            checked(AudioObjectGetPropertyData(object, &property, 0, nil, &pidSize, &actual),
                    "PID verification")
            guard actual == pid, identity.stillAlive else { fail("Audio source identity changed") }
            objects.append(object)
        }
        guard !objects.isEmpty else { fail("Refusing an empty audio tap") }
        let description = CATapDescription(stereoMixdownOfProcesses: objects)
        description.name = "10XEng assigned simulator"
        description.isPrivate = true
        description.isExclusive = false
        description.isProcessRestoreEnabled = false
        description.muteBehavior = .unmuted
        checked(AudioHardwareCreateProcessTap(description, &tap), "process tap (check macOS audio permission)")
        var format = AudioStreamBasicDescription()
        var size = UInt32(MemoryLayout<AudioStreamBasicDescription>.size)
        var property = address(kAudioTapPropertyFormat)
        checked(AudioObjectGetPropertyData(tap, &property, 0, nil, &size, &format), "tap format")
        guard format.mFormatID == kAudioFormatLinearPCM, format.mBitsPerChannel == 32,
              format.mFormatFlags & kAudioFormatFlagIsFloat != 0,
              format.mFormatFlags & kAudioFormatFlagIsBigEndian == 0,
              format.mSampleRate >= 8000, format.mSampleRate <= 192_000,
              (1 ... 2).contains(format.mChannelsPerFrame) else { fail("Unsupported audio tap format") }
        let composition: [String: Any] = [
            kAudioAggregateDeviceNameKey: "10XEng private audio capture",
            kAudioAggregateDeviceUIDKey: UUID().uuidString,
            kAudioAggregateDeviceIsPrivateKey: true,
            kAudioAggregateDeviceTapAutoStartKey: false,
            kAudioAggregateDeviceTapListKey: [[kAudioSubTapUIDKey: description.uuid.uuidString,
                                               kAudioSubTapDriftCompensationKey: true]],
        ]
        checked(AudioHardwareCreateAggregateDevice(composition as CFDictionary, &aggregate), "private aggregate")
        let rate = UInt32(format.mSampleRate)
        let channels = Int(format.mChannelsPerFrame)
        checked(AudioDeviceCreateIOProcIDWithBlock(&io, aggregate, DispatchQueue(label: "dev.tenxeng.10xEng.audio-input")) {
            _, input, _, _, _ in
            // Recheck process start times before every output; never follow a reused PID.
            guard manager.stillAlive && identities.allSatisfy({ $0.stillAlive }) else { return }
            let buffers = UnsafeMutableAudioBufferListPointer(UnsafeMutablePointer(mutating: input))
            guard let first = buffers.first, first.mData != nil else { return }
            let frames = Int(first.mDataByteSize) / 4 / max(Int(first.mNumberChannels), 1)
            guard frames > 0 && frames <= 8192 else { return }
            var pcm = [Float](repeating: 0, count: frames * channels)
            for channel in 0 ..< channels {
                let bufferIndex = buffers.count == 1 ? 0 : channel
                guard bufferIndex < buffers.count, let pointer = buffers[bufferIndex].mData else { return }
                let buffer = buffers[bufferIndex]
                let stride = Int(buffer.mNumberChannels)
                let lane = buffers.count == 1 ? channel : 0
                guard stride > lane && Int(buffer.mDataByteSize) >= frames * stride * 4 else { return }
                let values = pointer.assumingMemoryBound(to: Float.self)
                for frame in 0 ..< frames {
                    let value = values[frame * stride + lane]
                    pcm[frame * channels + channel] = value.isFinite ? max(-1, min(1, value)) : 0
                }
            }
            // Packet tag 4, sample-start Unix milliseconds, sample rate, channels, interleaved f32le.
            // Stamp the start of this callback's samples; bridge/video use the same host wall clock.
            var timestamp = (Date().timeIntervalSince1970 * 1000 - Double(frames) / Double(rate) * 1000).bitPattern.bigEndian
            var sampleRate = rate.bigEndian
            var packet = Data([4])
            withUnsafeBytes(of: &timestamp) { packet.append(contentsOf: $0) }
            withUnsafeBytes(of: &sampleRate) { packet.append(contentsOf: $0) }
            packet.append(UInt8(channels))
            pcm.withUnsafeBytes { packet.append(contentsOf: $0) }
            output.send(packet)
        }, "input callback")
        checked(AudioDeviceStart(aggregate, io), "start")
    }

    func stop() {
        if let io {
            AudioDeviceStop(aggregate, io)
            AudioDeviceDestroyIOProcID(aggregate, io)
            self.io = nil
        }
        if aggregate != 0 { AudioHardwareDestroyAggregateDevice(aggregate); aggregate = 0 }
        if tap != 0 { AudioHardwareDestroyProcessTap(tap); tap = 0 }
    }

    deinit { stop() }
}

if CommandLine.arguments.dropFirst() == ["--version"] { print(version); exit(0) }
guard CommandLine.arguments.count == 3, CommandLine.arguments[1] == "--simulator",
      let uuid = UUID(uuidString: CommandLine.arguments[2])
else {
    fail("Usage: audio-capture --simulator UUID | --version")
}

let simulator = uuid.uuidString
let parent = getppid()
if parent <= 1 { exit(0) }
let manager = launchManager(simulator)
let output = Output()
var capture: Capture?
func stop() -> Never {
    capture?.stop(); exit(0)
}

signal(SIGTERM, SIG_IGN)
signal(SIGINT, SIG_IGN)
let term = DispatchSource.makeSignalSource(signal: SIGTERM, queue: .main)
let interrupt = DispatchSource.makeSignalSource(signal: SIGINT, queue: .main)
term.setEventHandler { stop() }
interrupt.setEventHandler { stop() }
term.resume()
interrupt.resume()
let timer = DispatchSource.makeTimerSource(queue: .main)
timer.schedule(deadline: .now(), repeating: .milliseconds(250))
timer.setEventHandler {
    if getppid() != parent { stop() }
    let selected = sources(simulator, manager: manager)
    if selected != (capture?.identities ?? []) {
        capture?.stop()
        capture = nil
        if !selected.isEmpty { capture = Capture(selected, manager: manager, output: output) }
    }
}

timer.resume()
dispatchMain()
