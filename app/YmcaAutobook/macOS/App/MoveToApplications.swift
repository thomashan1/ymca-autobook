#if os(macOS)
import AppKit

/// Offers to move the app into Applications when it's opened from anywhere
/// else: the disk image, Downloads, the Desktop. Updates only work in place,
/// and a copy run from the disk image or Downloads goes missing when that is
/// ejected or cleaned up. Runs before the app starts, so nothing books from
/// the stray copy.
///
/// Test-only launch arguments: `-moveToApplicationsDir <folder>` stands in for
/// /Applications, and `-moveToApplicationsAnswer move|open|later` answers the
/// question without showing it.
enum MoveToApplications {
    enum Plan: Equatable {
        /// In Applications already, or a development build.
        case stay
        /// Copy this one into Applications (replacing an older copy there).
        case offerMove
        /// Applications already has this build or a newer one.
        case offerOpenInstalled
    }

    static let suppressKey = "moveToApplicationsSuppressed"
    static let appName = "YMCA Booker.app"

    /// What to do for an app at `appPath`, given the build already in the
    /// Applications folder (`nil` when there's none).
    static func plan(appPath: String, applications: [String],
                     installedBuild: String?, ownBuild: String) -> Plan {
        if isDevBuild(appPath) || isIn(appPath, applications) { return .stay }
        if let installed = installedBuild, installed.compare(ownBuild, options: .numeric) != .orderedAscending {
            return .offerOpenInstalled
        }
        return .offerMove
    }

    static func isIn(_ appPath: String, _ folders: [String]) -> Bool {
        let parent = (appPath as NSString).deletingLastPathComponent
        return folders.contains { parent == $0 || parent.hasPrefix($0 + "/") }
    }

    /// Xcode's builds and the release script's own archive.
    static func isDevBuild(_ appPath: String) -> Bool {
        ["/DerivedData/", "/Build/Products/", ".xcarchive/"].contains { appPath.contains($0) }
    }

    // MARK: - At launch

    @MainActor static func offerIfNeeded() {
        let defaults = UserDefaults.standard
        if defaults.bool(forKey: suppressKey) { return }
        let fm = FileManager.default
        let running = Bundle.main.bundleURL.resolvingSymlinksInPath()
        // A downloaded app runs from a temporary copy; decide by where it really is.
        let here = original(of: running)?.resolvingSymlinksInPath() ?? running
        let override = defaults.string(forKey: "moveToApplicationsDir")
        let home = fm.homeDirectoryForCurrentUser.path
        let applications = override.map { [$0] } ?? ["/Applications", home + "/Applications"]
        let dest = URL(fileURLWithPath: applications[0]).appendingPathComponent(appName)
        let ownBuild = Bundle.main.object(forInfoDictionaryKey: "CFBundleVersion") as? String ?? "0"
        let installedBuild = Bundle(url: dest)?.object(forInfoDictionaryKey: "CFBundleVersion") as? String

        let plan = plan(appPath: here.path, applications: applications,
                        installedBuild: installedBuild, ownBuild: ownBuild)
        NSLog("MoveToApplications: %@ (running at %@) -> %@", "\(plan)", running.path, here.path)
        guard plan != .stay else { return }

        let app = NSApplication.shared
        app.setActivationPolicy(.regular)
        app.activate(ignoringOtherApps: true)

        let answer = defaults.string(forKey: "moveToApplicationsAnswer")
        let alert = NSAlert()
        switch plan {
        case .offerMove:
            alert.messageText = "Move YMCA Booker to Applications?"
            alert.informativeText = installedBuild == nil
                ? "It needs to be in the Applications folder to update itself and keep booking. Your classes and settings stay as they are."
                : "Applications has an older YMCA Booker. This one replaces it; your classes and settings stay as they are."
            alert.addButton(withTitle: "Move to Applications")
        case .offerOpenInstalled:
            alert.messageText = "YMCA Booker is already in Applications"
            alert.informativeText = "Open that one instead? This copy isn't needed and goes to the Trash."
            alert.addButton(withTitle: "Open the One in Applications")
        case .stay:
            return
        }
        alert.addButton(withTitle: "Not Now")
        alert.showsSuppressionButton = true
        alert.suppressionButton?.title = "Don't ask again"

        #if DEBUG
        if let path = defaults.string(forKey: "moveToApplicationsSnapshot") { snapshot(alert, to: path); exit(0) }
        #endif
        let yes: Bool
        if let answer {
            yes = answer != "later"
        } else {
            yes = alert.runModal() == .alertFirstButtonReturn
            if !yes, alert.suppressionButton?.state == .on { defaults.set(true, forKey: suppressKey) }
        }
        guard yes else { return }

        do {
            if plan == .offerMove { try install(to: dest) }
            // Never the copy in Applications, whatever path led here.
            if !isIn(here.path, applications), here.standardizedFileURL != dest.standardizedFileURL { trash(here) }
            open(dest)
            exit(0)
        } catch {
            let failed = NSAlert()
            failed.messageText = "Couldn't move YMCA Booker"
            failed.informativeText = "Drag it into the Applications folder in the Finder window, then open it from there.\n\n\(error.localizedDescription)"
            if answer == nil { failed.runModal() }
            NSWorkspace.shared.activateFileViewerSelecting([here])
        }
    }

    /// Copies the app into place next to the old one, then swaps them, so a
    /// failed copy leaves the old one where it was.
    private static func install(to dest: URL) throws {
        let fm = FileManager.default
        quit(runningAt: dest)
        let staged = dest.deletingLastPathComponent().appendingPathComponent(".YMCA Booker.app.moving")
        try? fm.removeItem(at: staged)
        try run("/usr/bin/ditto", [Bundle.main.bundleURL.path, staged.path])
        // Copied by the app, not the Finder, so drop the download flag that
        // would make macOS run it from a temporary copy again.
        do { try run("/usr/bin/xattr", ["-dr", "com.apple.quarantine", staged.path]) }
        catch { NSLog("MoveToApplications: couldn't clear the download flag: %@", "\(error)") }
        if fm.fileExists(atPath: dest.path) {
            do { try fm.trashItem(at: dest, resultingItemURL: nil) } catch { try fm.removeItem(at: dest) }
        }
        try fm.moveItem(at: staged, to: dest)
    }

    /// An older copy running from Applications quits before it's replaced.
    private static func quit(runningAt dest: URL) {
        let me = NSRunningApplication.current.processIdentifier
        let running = NSRunningApplication.runningApplications(withBundleIdentifier: Bundle.main.bundleIdentifier ?? "")
            .filter { $0.processIdentifier != me && $0.bundleURL?.resolvingSymlinksInPath() == dest.resolvingSymlinksInPath() }
        for app in running {
            app.terminate()
            let deadline = Date().addingTimeInterval(10)
            while !app.isTerminated && Date() < deadline { RunLoop.current.run(until: Date().addingTimeInterval(0.2)) }
            if !app.isTerminated { app.forceTerminate() }
        }
    }

    /// The running copy if it's already open, otherwise a fresh launch, with
    /// this launch's arguments passed on.
    private static func open(_ dest: URL) {
        let me = NSRunningApplication.current.processIdentifier
        if let running = NSRunningApplication.runningApplications(withBundleIdentifier: Bundle.main.bundleIdentifier ?? "")
            .first(where: { $0.processIdentifier != me && $0.bundleURL?.resolvingSymlinksInPath() == dest.resolvingSymlinksInPath() }) {
            running.activate(options: [])
            return
        }
        let config = NSWorkspace.OpenConfiguration()
        config.createsNewApplicationInstance = true
        config.arguments = Array(CommandLine.arguments.dropFirst())
        let done = DispatchSemaphore(value: 0)
        NSWorkspace.shared.openApplication(at: dest, configuration: config) { _, _ in done.signal() }
        _ = done.wait(timeout: .now() + 15)
    }

    /// Off to the Trash if it can go (not from a disk image, which is read-only).
    private static func trash(_ url: URL) {
        try? FileManager.default.trashItem(at: url, resultingItemURL: nil)
    }

    /// Where the app really is. macOS runs a downloaded app from a temporary
    /// copy until it's moved, and only Security knows the original's path.
    private static func original(of url: URL) -> URL? {
        guard url.path.contains("/AppTranslocation/") else { return url }
        guard let lib = dlopen("/System/Library/Frameworks/Security.framework/Security", RTLD_LAZY),
              let sym = dlsym(lib, "SecTranslocateCreateOriginalPathForURL") else { return nil }
        typealias Original = @convention(c) (CFURL, UnsafeMutablePointer<Unmanaged<CFError>?>?) -> Unmanaged<CFURL>?
        let original = unsafeBitCast(sym, to: Original.self)
        return original(url as CFURL, nil)?.takeRetainedValue() as URL?
    }

    #if DEBUG
    /// The question as a picture, for checking how it reads.
    @MainActor private static func snapshot(_ alert: NSAlert, to path: String) {
        alert.layout()
        let window = alert.window
        window.appearance = NSAppearance(named: .aqua)
        window.orderFront(nil)
        window.display()
        guard let view = window.contentView?.superview ?? window.contentView,
              let rep = view.bitmapImageRepForCachingDisplay(in: view.bounds) else { return }
        view.cacheDisplay(in: view.bounds, to: rep)
        try? rep.representation(using: .png, properties: [:])?.write(to: URL(fileURLWithPath: path))
    }
    #endif

    private static func run(_ tool: String, _ args: [String]) throws {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: tool)
        p.arguments = args
        try p.run()
        p.waitUntilExit()
        if p.terminationStatus != 0 {
            throw NSError(domain: "MoveToApplications", code: Int(p.terminationStatus),
                          userInfo: [NSLocalizedDescriptionKey: "\((tool as NSString).lastPathComponent) failed (\(p.terminationStatus))"])
        }
    }
}
#endif
