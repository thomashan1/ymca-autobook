#if os(iOS)
import CoreImage.CIFilterBuiltins
import CoreLocation
import PhotosUI
import SwiftUI
import UserNotifications
import Vision
import VisionKit

// Your YMCA check-in code, and an alert when you arrive at a branch you picked.
// The member number stays on this device: not in iCloud, not on the Mac.

extension Notification.Name {
    /// Tapping an arrival alert: show the check-in code.
    static let showCheckIn = Notification.Name("showCheckIn")
}

@MainActor
final class CheckIn: ObservableObject {
    static let shared = CheckIn()

    @Published private(set) var number: String? = UserDefaults.standard.string(forKey: "checkInNumber")
    @Published private(set) var branches: Set<Int> = Set(UserDefaults.standard.array(forKey: "checkInBranches") as? [Int] ?? [])
    @Published private(set) var problem: String?

    func setNumber(_ raw: String?) {
        let n = raw.map(Self.clean).flatMap { $0.isEmpty ? nil : $0 }
        number = n
        UserDefaults.standard.set(n, forKey: "checkInNumber")
        Task { await refreshAlerts() }
    }

    func toggle(_ branch: Int) {
        if branches.contains(branch) { branches.remove(branch) } else { branches.insert(branch) }
        UserDefaults.standard.set(Array(branches).sorted(), forKey: "checkInBranches")
        Task { await refreshAlerts() }
    }

    /// The YMCA's own QR code holds just the member number.
    nonisolated static func clean(_ s: String) -> String {
        s.trimmingCharacters(in: .whitespacesAndNewlines)
    }

    // MARK: Arrival alerts

    private let location = LocationAsk()
    static let alertPrefix = "arrive-"

    /// One location alert per picked branch, repeating on every arrival. iOS
    /// allows an app 20 such places; there are 9 branches.
    func refreshAlerts() async {
        let center = UNUserNotificationCenter.current()
        let old = await center.pendingNotificationRequests().map(\.identifier).filter { $0.hasPrefix(Self.alertPrefix) }
        center.removePendingNotificationRequests(withIdentifiers: old)
        problem = nil
        guard let number, !branches.isEmpty else { return }

        let granted = (try? await center.requestAuthorization(options: [.alert, .sound])) ?? false
        guard granted else { problem = "Notifications are off for YMCA Booker. Turn them on in Settings."; return }
        guard await location.whenInUse() else {
            problem = "Location is off for YMCA Booker. Allow it (While Using the App) in Settings, so iOS can tell when you arrive."
            return
        }
        for id in branches.sorted() {
            let b = Branch(id)
            guard let c = b.coordinate else { continue }
            let content = UNMutableNotificationContent()
            content.title = "At \(b.name) YMCA"
            content.body = "Tap for your check-in code."
            content.sound = .default
            content.userInfo = ["checkIn": true]
            if let a = Self.qrAttachment(number, id: id) { content.attachments = [a] }
            let region = CLCircularRegion(center: .init(latitude: c.latitude, longitude: c.longitude),
                                          radius: 150, identifier: "\(Self.alertPrefix)\(id)")
            region.notifyOnEntry = true
            region.notifyOnExit = false
            let trigger = UNLocationNotificationTrigger(region: region, repeats: true)
            try? await center.add(UNNotificationRequest(identifier: "\(Self.alertPrefix)\(id)", content: content, trigger: trigger))
        }
    }

    /// The code as a picture on the alert: press and hold it to scan from the lock screen.
    private static func qrAttachment(_ number: String, id: Int) -> UNNotificationAttachment? {
        guard let data = qrImage(number, scale: 12)?.pngData() else { return nil }
        let url = FileManager.default.temporaryDirectory.appendingPathComponent("checkin-\(id).png")
        guard (try? data.write(to: url)) != nil else { return nil }
        return try? UNNotificationAttachment(identifier: "qr", url: url)
    }

    nonisolated static func qrImage(_ text: String, scale: CGFloat = 10) -> UIImage? {
        let f = CIFilter.qrCodeGenerator()
        f.message = Data(text.utf8)
        f.correctionLevel = "M"
        guard let out = f.outputImage?.transformed(by: .init(scaleX: scale, y: scale)),
              let cg = CIContext().createCGImage(out, from: out.extent) else { return nil }
        return UIImage(cgImage: cg)
    }

    /// The first barcode or QR code in a picture (a screenshot of the YMCA app).
    nonisolated static func readCode(in image: CGImage) -> String? {
        let request = VNDetectBarcodesRequest()
        try? VNImageRequestHandler(cgImage: image).perform([request])
        return request.results?.compactMap(\.payloadStringValue).first.map(clean)
    }
}

/// Asks for location While Using the App, which is all an arrival alert needs.
private final class LocationAsk: NSObject, CLLocationManagerDelegate {
    private let manager = CLLocationManager()
    private var waiting: CheckedContinuation<Bool, Never>?

    override init() {
        super.init()
        manager.delegate = self
    }

    @MainActor func whenInUse() async -> Bool {
        switch manager.authorizationStatus {
        case .authorizedWhenInUse, .authorizedAlways: return true
        case .denied, .restricted: return false
        default:
            return await withCheckedContinuation { c in
                waiting = c
                manager.requestWhenInUseAuthorization()
            }
        }
    }

    func locationManagerDidChangeAuthorization(_ m: CLLocationManager) {
        guard m.authorizationStatus != .notDetermined, let c = waiting else { return }
        waiting = nil
        c.resume(returning: [.authorizedWhenInUse, .authorizedAlways].contains(m.authorizationStatus))
    }
}

// MARK: Settings

/// Settings → Check-in code.
struct CheckInSettings: View {
    @ObservedObject private var checkIn = CheckIn.shared
    @State private var typing = false
    @State private var typed = ""
    @State private var photo: PhotosPickerItem?
    @State private var scanning = false
    @State private var readError: String?
    @State private var showing = false

    var body: some View {
        Form {
            Section {
                if let n = checkIn.number {
                    Button { showing = true } label: {
                        HStack(spacing: 14) {
                            if let img = CheckIn.qrImage(n, scale: 4) {
                                Image(uiImage: img).interpolation(.none).resizable().frame(width: 64, height: 64)
                            }
                            VStack(alignment: .leading) {
                                Text(n).font(.title3.monospacedDigit().weight(.semibold)).foregroundStyle(.primary)
                                Text("Show full screen").font(.subheadline).foregroundStyle(Theme.accent)
                            }
                        }
                    }
                    .tint(.primary)
                }
                Button { typed = checkIn.number ?? ""; typing = true } label: {
                    Label("Type the number", systemImage: "keyboard")
                }
                PhotosPicker(selection: $photo, matching: .screenshots) {
                    Label("Pick a screenshot of your barcode", systemImage: "photo")
                }
                if DataScannerViewController.isSupported {
                    Button { scanning = true } label: { Label("Scan with the camera", systemImage: "camera.viewfinder") }
                }
                if let readError { Text(readError).font(.caption).foregroundStyle(.red) }
                if checkIn.number != nil {
                    Button("Remove", role: .destructive) { checkIn.setNumber(nil) }
                }
            } header: {
                Text("Your check-in code")
            } footer: {
                Text("The number under the barcode in the YMCA app (Check-In → Your Barcode) or on your card. Take a screenshot of that screen and pick it here, or scan your card. It stays on this device.")
            }

            Section {
                ForEach(Branch.all) { b in
                    Button { checkIn.toggle(b.id) } label: {
                        HStack {
                            Text(b.name).foregroundStyle(.primary)
                            Spacer()
                            if checkIn.branches.contains(b.id) { Image(systemName: "checkmark").foregroundStyle(Theme.accent) }
                        }
                    }
                    .tint(.primary)
                }
                if let p = checkIn.problem {
                    Text(p).font(.caption).foregroundStyle(.orange)
                    Button("Open Settings") { UIApplication.shared.open(URL(string: UIApplication.openSettingsURLString)!) }
                }
            } header: {
                Text("Alert when I arrive at")
            } footer: {
                Text(checkIn.number == nil
                     ? "Add your check-in code first."
                     : "When you get to a YMCA you picked, an alert brings up your check-in code. Press and hold the alert to see the code without opening the app.")
            }
            .disabled(checkIn.number == nil)
        }
        .navigationTitle("Check-in code")
        .alert("Member number", isPresented: $typing) {
            TextField("12345678", text: $typed).keyboardType(.asciiCapable).textInputAutocapitalization(.never)
            Button("Save") { checkIn.setNumber(typed); readError = nil }
            Button("Cancel", role: .cancel) {}
        }
        .onChange(of: photo) { _, item in
            guard let item else { return }
            Task {
                defer { photo = nil }
                guard let data = try? await item.loadTransferable(type: Data.self),
                      let cg = UIImage(data: data)?.cgImage else { readError = "Couldn't open that picture."; return }
                if let code = CheckIn.readCode(in: cg) { checkIn.setNumber(code); readError = nil }
                else { readError = "No barcode found in that picture. Try a screenshot of the YMCA app's barcode screen." }
            }
        }
        .sheet(isPresented: $scanning) {
            BarcodeScanner { code in
                checkIn.setNumber(code)
                readError = nil
                scanning = false
            }
            .ignoresSafeArea()
        }
        .fullScreenCover(isPresented: $showing) { CheckInCodeView() }
        .task { await checkIn.refreshAlerts() }
    }
}

/// The camera, stopping at the first barcode or QR code it sees.
private struct BarcodeScanner: UIViewControllerRepresentable {
    let found: (String) -> Void

    func makeUIViewController(context: Context) -> DataScannerViewController {
        let v = DataScannerViewController(recognizedDataTypes: [.barcode()], qualityLevel: .accurate,
                                          isHighlightingEnabled: true)
        v.delegate = context.coordinator
        try? v.startScanning()
        return v
    }

    func updateUIViewController(_ v: DataScannerViewController, context: Context) {}
    func makeCoordinator() -> Coordinator { Coordinator(found: found) }

    final class Coordinator: NSObject, DataScannerViewControllerDelegate {
        let found: (String) -> Void
        private var done = false
        init(found: @escaping (String) -> Void) { self.found = found }

        func dataScanner(_ s: DataScannerViewController, didAdd items: [RecognizedItem], allItems: [RecognizedItem]) {
            guard !done else { return }
            for case .barcode(let b) in items {
                if let text = b.payloadStringValue.map(CheckIn.clean), !text.isEmpty {
                    done = true
                    s.stopScanning()
                    found(text)
                    return
                }
            }
        }
    }
}

// MARK: The code, full screen

struct CheckInCodeView: View {
    @ObservedObject private var checkIn = CheckIn.shared
    @Environment(\.dismiss) private var dismiss
    @State private var brightness: CGFloat?

    var body: some View {
        VStack(spacing: 24) {
            Spacer()
            Text("YMCA check-in").font(.title2.weight(.bold))
            if let n = checkIn.number, let img = CheckIn.qrImage(n) {
                Image(uiImage: img).interpolation(.none).resizable().scaledToFit()
                    .frame(maxWidth: 300).padding(20).background(.white, in: RoundedRectangle(cornerRadius: 16))
                Text(n).font(.title.monospacedDigit().weight(.semibold))
            } else {
                Text("No check-in code yet. Add it in Settings → Check-in code.").multilineTextAlignment(.center).padding()
            }
            Spacer()
            Button("Done") { dismiss() }.buttonStyle(.borderedProminent).padding(.bottom)
        }
        .frame(maxWidth: .infinity)
        // Bright, so the front desk scanner reads it first time.
        .onAppear {
            brightness = UIScreen.main.brightness
            UIScreen.main.brightness = 1
        }
        .onDisappear { if let brightness { UIScreen.main.brightness = brightness } }
    }
}
#endif
