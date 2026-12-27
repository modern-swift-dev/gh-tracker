// Shows a notification: notifier.py starts it with a title, a text, and the page to open, or with "check" to only find
// out whether macOS allows it. It prints "allowed", "denied" or what went wrong. A click on the notification starts it
// again, with nothing, and hands it that page.
import AppKit
import UserNotifications

final class Notifier: NSObject, NSApplicationDelegate, UNUserNotificationCenterDelegate {
    private static let page = "page"
    private let center = UNUserNotificationCenter.current()

    func applicationWillFinishLaunching(_: Notification) {
        center.delegate = self  // Later, the click that started the app would be lost.
    }

    func applicationDidFinishLaunching(_: Notification) {
        let arguments = Array(CommandLine.arguments.dropFirst())
        guard !arguments.isEmpty else {
            // Started by a click, which quits once it opened its page. Or by hand: there is nothing to do.
            DispatchQueue.main.asyncAfter(deadline: .now() + 10) { NSApp.terminate(nil) }
            return
        }
        DispatchQueue.main.asyncAfter(deadline: .now() + 5 * 60) { Self.quit(saying: "denied") }  // You didn't answer.
        center.requestAuthorization(options: [.alert]) { [center] isAllowed, error in
            guard isAllowed else {
                let isRefusal = error == nil || (error as? UNError)?.code == .notificationsNotAllowed
                return Self.quit(saying: isRefusal ? "denied" : error!.localizedDescription)
            }
            guard arguments.count == 3 else { return Self.quit(saying: "allowed") }
            let content = UNMutableNotificationContent()
            content.title = arguments[0]
            content.body = arguments[1].replacingOccurrences(of: "%", with: "%%")  // As Apple's documentation asks, of the body only.
            content.userInfo = [Self.page: arguments[2]]
            center.add(UNNotificationRequest(identifier: UUID().uuidString, content: content, trigger: nil)) { error in
                Self.quit(saying: error?.localizedDescription ?? "allowed")
            }
        }
    }

    func userNotificationCenter(_: UNUserNotificationCenter, willPresent _: UNNotification, withCompletionHandler show: @escaping (UNNotificationPresentationOptions) -> Void) {
        show([.banner, .list])
    }

    func userNotificationCenter(_: UNUserNotificationCenter, didReceive response: UNNotificationResponse, withCompletionHandler done: @escaping () -> Void) {
        if response.actionIdentifier == UNNotificationDefaultActionIdentifier, let url = Self.address(of: response.notification.request.content.userInfo[Self.page]) {
            NSWorkspace.shared.open(url)
        }
        done()
        DispatchQueue.main.async { NSApp.terminate(nil) }
    }

    /// A page of gh-tracker's; nil for any other address.
    private static func address(of page: Any?) -> URL? {
        guard let page = page as? String,
              let own = (Bundle.main.object(forInfoDictionaryKey: "GHTAddress") as? String).flatMap(URL.init(string:)),
              let url = URL(string: page, relativeTo: own)?.absoluteURL,
              url.scheme == own.scheme, url.host == own.host, url.port == own.port, url.user == nil
        else { return nil }
        return url
    }

    private static func quit(saying answer: String) {
        DispatchQueue.main.async {
            print(answer)
            NSApp.terminate(nil)  // Which writes what is printed.
        }
    }
}

let notifier = Notifier()
NSApplication.shared.delegate = notifier
NSApplication.shared.run()
