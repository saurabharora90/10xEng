// A device-scoped fixture proves input and audible capture, rather than command exit codes.
import AVFoundation
import UIKit

final class Controller: UIViewController {
    private let input = UITextField()
    private var taps = 0
    private let engine = AVAudioEngine()
    private var player: AVAudioPlayerNode?

    override func viewDidLoad() {
        super.viewDidLoad()
        view.backgroundColor = .systemBlue
        let button = UIButton(type: .system)
        button.setTitle("Verify touch", for: .normal)
        button.backgroundColor = .white
        button.accessibilityIdentifier = "readiness-touch"
        button.addTarget(self, action: #selector(tapped), for: .touchUpInside)
        view.addSubview(button)
        input.backgroundColor = .white
        input.placeholder = "Verify keyboard"
        input.autocorrectionType = .no
        input.autocapitalizationType = .none
        input.accessibilityIdentifier = "readiness-keyboard"
        input.addTarget(self, action: #selector(changed), for: .editingChanged)
        view.addSubview(input)
        // Fixed normalized centers are consumed by readiness.cjs.
        button.frame = CGRect(x: 20, y: view.bounds.height * 0.35 - 25,
                              width: view.bounds.width - 40, height: 50)
        input.frame = CGRect(x: 20, y: view.bounds.height * 0.55 - 25,
                             width: view.bounds.width - 40, height: 50)
        writeState()
        do {
            try AVAudioSession.sharedInstance().setCategory(.playback)
            try AVAudioSession.sharedInstance().setActive(true)
            let format = AVAudioFormat(standardFormatWithSampleRate: 48000, channels: 2)!
            let buffer = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: 48000)!
            buffer.frameLength = 48000
            for channel in 0..<2 {
                for frame in 0..<48000 {
                    buffer.floatChannelData![channel][frame] = Float(sin(Double(frame) * 2 * .pi * 440 / 48000)) * 0.2
                }
            }
            let source = AVAudioPlayerNode()
            player = source
            engine.attach(source)
            engine.connect(source, to: engine.mainMixerNode, format: format)
            try engine.start()
            source.scheduleBuffer(buffer, at: nil, options: .loops)
            source.play()
        } catch {
            NSLog("Readiness tone failed: %@", String(describing: error))
        }
    }

    @objc private func tapped() { taps += 1; writeState() }
    @objc private func changed() { writeState() }
    private func writeState() {
        let url = FileManager.default.urls(for: .documentDirectory, in: .userDomainMask)[0]
            .appendingPathComponent("readiness.json")
        let state: [String: Any] = ["taps": taps, "text": input.text ?? ""]
        if let data = try? JSONSerialization.data(withJSONObject: state) {
            try? data.write(to: url, options: .atomic)
        }
    }
}

final class SceneDelegate: UIResponder, UIWindowSceneDelegate {
    var window: UIWindow?
    func scene(_ scene: UIScene, willConnectTo session: UISceneSession,
               options connectionOptions: UIScene.ConnectionOptions) {
        guard let scene = scene as? UIWindowScene else { return }
        let window = UIWindow(windowScene: scene)
        window.rootViewController = Controller()
        window.makeKeyAndVisible()
        self.window = window
    }
}

@main final class App: UIResponder, UIApplicationDelegate {
    func application(_ application: UIApplication,
                     configurationForConnecting connectingSceneSession: UISceneSession,
                     options: UIScene.ConnectionOptions) -> UISceneConfiguration {
        let configuration = UISceneConfiguration(name: "Readiness", sessionRole: connectingSceneSession.role)
        configuration.delegateClass = SceneDelegate.self
        return configuration
    }
}
