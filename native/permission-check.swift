// Loaded by the managed Python process, so requests are not attributed to Terminal.
import ApplicationServices
import AppKit
import CoreGraphics

@_cdecl("mobile_dev_accessibility_allowed")
public func accessibilityAllowed() -> Int32 {
    return AXIsProcessTrusted() && CGPreflightPostEventAccess() ? 1 : 0
}

@_cdecl("mobile_dev_request_accessibility")
public func requestAccessibility() {
    let options = [kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String: true]
    _ = AXIsProcessTrustedWithOptions(options as CFDictionary)
    _ = CGRequestPostEventAccess()
}

@_cdecl("mobile_dev_focus_device")
public func focusDevice(_ name: UnsafePointer<CChar>) -> Int32 {
    let expected = String(cString: name)
    for application in NSRunningApplication.runningApplications(withBundleIdentifier: "com.apple.dt.Devices") {
        let element = AXUIElementCreateApplication(application.processIdentifier)
        var value: CFTypeRef?
        guard AXUIElementCopyAttributeValue(element, kAXWindowsAttribute as CFString, &value) == .success,
              let windows = value as? [AXUIElement] else { continue }
        for window in windows {
            var title: CFTypeRef?
            guard AXUIElementCopyAttributeValue(window, kAXTitleAttribute as CFString, &title) == .success,
                  let text = title as? String,
                  text == expected || text.hasPrefix(expected + " – ") else { continue }
            application.activate(options: [])
            _ = AXUIElementSetAttributeValue(element, kAXFocusedWindowAttribute as CFString, window)
            return AXUIElementPerformAction(window, kAXRaiseAction as CFString) == .success ? 1 : 0
        }
    }
    return 0
}
