import AppKit

struct Frame {
    let width: Int
    let height: Int
    let bytes: Data
}

final class Viewer: NSObject, NSApplicationDelegate {
    private var window: NSWindow?
    private var imageView: NSImageView?
    private let lock = NSLock()
    private var latest: Frame?
    private var shownSize = NSSize.zero

    func applicationDidFinishLaunching(_ notification: Notification) {
        let window = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 480, height: 360),
            styleMask: [.titled, .closable, .miniaturizable, .resizable],
            backing: .buffered,
            defer: false
        )
        window.title = "grok-fm"
        let view = NSImageView(frame: window.contentView?.bounds ?? .zero)
        view.autoresizingMask = [.width, .height]
        view.imageScaling = .scaleProportionallyUpOrDown
        window.contentView?.addSubview(view)
        window.center()
        window.makeKeyAndOrderFront(nil)
        self.window = window
        self.imageView = view
        NSApp.activate(ignoringOtherApps: true)
        Thread.detachNewThread { self.readLoop() }
        Timer.scheduledTimer(withTimeInterval: 1.0 / 30.0, repeats: true) { [weak self] _ in
            self?.paint()
        }
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        true
    }

    private func readLoop() {
        let handle = FileHandle.standardInput
        while let frame = readFrame(handle) {
            lock.lock()
            latest = frame
            lock.unlock()
        }
        DispatchQueue.main.async {
            NSApp.terminate(nil)
        }
    }

    private func readExact(_ handle: FileHandle, _ count: Int) -> Data? {
        var data = Data()
        while data.count < count {
            let chunk = handle.readData(ofLength: count - data.count)
            if chunk.isEmpty {
                return nil
            }
            data.append(chunk)
        }
        return data
    }

    private func readU32(_ data: Data, _ offset: Int) -> Int {
        var value: UInt32 = 0
        _ = withUnsafeMutableBytes(of: &value) { dest in
            data.copyBytes(to: dest, from: offset..<(offset + 4))
        }
        return Int(UInt32(littleEndian: value))
    }

    private func readFrame(_ handle: FileHandle) -> Frame? {
        guard let header = readExact(handle, 8) else { return nil }
        let width = readU32(header, 0)
        let height = readU32(header, 4)
        if width <= 0 || height <= 0 || width > 1920 || height > 1920 {
            return nil
        }
        guard let bytes = readExact(handle, width * height * 3) else { return nil }
        return Frame(width: width, height: height, bytes: bytes)
    }

    private func paint() {
        lock.lock()
        let frame = latest
        lock.unlock()
        guard let frame, let view = imageView else { return }
        guard let rep = NSBitmapImageRep(
            bitmapDataPlanes: nil,
            pixelsWide: frame.width,
            pixelsHigh: frame.height,
            bitsPerSample: 8,
            samplesPerPixel: 3,
            hasAlpha: false,
            isPlanar: false,
            colorSpaceName: .deviceRGB,
            bytesPerRow: frame.width * 3,
            bitsPerPixel: 24
        ), let dest = rep.bitmapData else { return }
        frame.bytes.withUnsafeBytes { raw in
            if let base = raw.baseAddress {
                dest.update(from: base.assumingMemoryBound(to: UInt8.self), count: frame.bytes.count)
            }
        }
        let image = NSImage(size: NSSize(width: frame.width, height: frame.height))
        image.addRepresentation(rep)
        view.image = image
        let size = NSSize(width: frame.width, height: frame.height)
        if shownSize != size {
            window?.setContentSize(size)
            shownSize = size
        }
    }
}

@main
enum Main {
    static func main() {
        let app = NSApplication.shared
        let viewer = Viewer()
        app.setActivationPolicy(.regular)
        app.delegate = viewer
        app.run()
    }
}
