import AppKit
import Foundation

@main
struct FMVideo {
    static func main() {
        let args = CommandLine.arguments
        guard args.count >= 4 else {
            fputs("usage: fm-video OUT.mp4 SECONDS PROMPT...\n", stderr)
            exit(2)
        }
        let out = URL(fileURLWithPath: args[1])
        let seconds = min(10, max(3, Int(args[2]) ?? 5))
        let prompt = args.dropFirst(3).joined(separator: " ")
        do {
            try render(prompt: prompt, seconds: seconds, to: out)
            print(out.path)
        } catch {
            fputs("\(error)\n", stderr)
            exit(1)
        }
    }

    static func render(prompt: String, seconds: Int, to out: URL) throws {
        let fps = 12
        let frames = seconds * fps
        let width = 1280
        let height = 720
        let dir = FileManager.default.temporaryDirectory
            .appendingPathComponent("fm-video-\(ProcessInfo.processInfo.processIdentifier)")
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: dir) }
        for index in 0..<frames {
            let url = dir.appendingPathComponent(String(format: "f-%04d.jpg", index))
            try draw(prompt: prompt, frame: index, fps: fps, seconds: seconds, width: width, height: height, to: url)
        }
        let ffmpeg = ["/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg"].first {
            FileManager.default.isExecutableFile(atPath: $0)
        }
        guard let ffmpeg else {
            throw CocoaError(.fileNoSuchFile)
        }
        try FileManager.default.createDirectory(at: out.deletingLastPathComponent(), withIntermediateDirectories: true)
        let task = Process()
        task.executableURL = URL(fileURLWithPath: ffmpeg)
        task.arguments = [
            "-y", "-loglevel", "error",
            "-framerate", String(fps),
            "-i", dir.appendingPathComponent("f-%04d.jpg").path,
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-movflags", "+faststart",
            out.path,
        ]
        let pipe = Pipe()
        task.standardError = pipe
        try task.run()
        task.waitUntilExit()
        if task.terminationStatus != 0 || !FileManager.default.fileExists(atPath: out.path) {
            let err = String(data: pipe.fileHandleForReading.readDataToEndOfFile(), encoding: .utf8) ?? ""
            throw NSError(domain: "fm-video", code: Int(task.terminationStatus), userInfo: [
                NSLocalizedDescriptionKey: err,
            ])
        }
    }

    static func plain(_ prompt: String) -> String {
        prompt.lowercased().replacingOccurrences(of: "ё", with: "е")
    }

    static func ballColor(_ text: String) -> (CGFloat, CGFloat, CGFloat) {
        if text.contains("зелен") || text.contains("green") {
            return (0.16, 0.72, 0.28)
        }
        if text.contains("желт") || text.contains("yellow") {
            return (0.95, 0.82, 0.16)
        }
        if text.contains("оранж") {
            return (0.95, 0.52, 0.12)
        }
        if text.contains("голуб") || text.contains("синий") || text.contains("синего") || text.contains("blue") {
            return (0.20, 0.48, 0.92)
        }
        if text.contains("бел") || text.contains("white") {
            return (0.96, 0.96, 0.96)
        }
        if text.contains("черн") || text.contains("black") {
            return (0.14, 0.14, 0.16)
        }
        if text.contains("фиолет") {
            return (0.52, 0.28, 0.78)
        }
        if text.contains("розов") {
            return (0.95, 0.46, 0.62)
        }
        return (0.90, 0.18, 0.20)
    }

    static func draw(prompt: String, frame: Int, fps: Int, seconds: Int, width: Int, height: Int, to url: URL) throws {
        guard let ctx = CGContext(
            data: nil,
            width: width,
            height: height,
            bitsPerComponent: 8,
            bytesPerRow: 0,
            space: CGColorSpaceCreateDeviceRGB(),
            bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue
        ) else {
            throw CocoaError(.fileWriteUnknown)
        }
        let w = CGFloat(width)
        let h = CGFloat(height)
        let text = plain(prompt)
        let time = CGFloat(frame) / CGFloat(fps)
        let progress = CGFloat(frame) / CGFloat(max(1, seconds * fps - 1))
        let calm = text.contains("спокой") || text.contains("тих") || text.contains("слегка")
        let zoomIn = text.contains("приближ") || text.contains("камер")
        let wantsSun = text.contains("солн") || text.contains("sun")
        let color = ballColor(text)
        let drift: CGFloat = calm ? 0.06 : 0.16
        let bob = sin(time * (calm ? 0.9 : 1.8)) * (calm ? 8 : 16)
        let ballX = w * (0.5 + drift * sin(time * (calm ? 0.28 : 0.55)))
        let ballY = h * 0.46 + bob
        let zoom: CGFloat = zoomIn ? (1 + 1.05 * progress) : 1
        ctx.saveGState()
        ctx.translateBy(x: ballX, y: ballY)
        ctx.scaleBy(x: zoom, y: zoom)
        ctx.translateBy(x: -ballX, y: -ballY)
        let pad = max(w, h) * 2
        ctx.setFillColor(CGColor(red: 0.55, green: 0.78, blue: 0.96, alpha: 1))
        ctx.fill(CGRect(x: -pad, y: -pad, width: w + pad * 2, height: h + pad * 2))
        ctx.setFillColor(CGColor(red: 0.12, green: 0.46, blue: 0.74, alpha: 1))
        ctx.fill(CGRect(x: -pad, y: -pad, width: w + pad * 2, height: h * 0.58 + pad))
        ctx.setStrokeColor(CGColor(red: 0.86, green: 0.95, blue: 1, alpha: 0.85))
        ctx.setLineWidth(calm ? 3 : 4)
        let bands = calm ? 3 : 4
        for band in 0..<bands {
            let base = h * (0.24 + CGFloat(band) * (calm ? 0.07 : 0.08))
            ctx.move(to: CGPoint(x: -pad, y: base))
            var x = -pad
            let step: CGFloat = 80
            while x <= w + pad {
                let lift = sin((x / 90) + time * (calm ? 0.8 : 2.0) + CGFloat(band)) * (calm ? 6 : 12)
                ctx.addQuadCurve(
                    to: CGPoint(x: x + step, y: base),
                    control: CGPoint(x: x + step / 2, y: base + lift)
                )
                x += step
            }
            ctx.strokePath()
        }
        if text.contains("пальм") || text.contains("palm") {
            for index in 0..<3 {
                let x = w * (0.18 + 0.28 * CGFloat(index))
                let sway = sin(time * (calm ? 0.6 : 1.4) + CGFloat(index)) * (calm ? 8 : 18)
                paintPalm(ctx, x: x, ground: h * 0.08, sway: sway)
            }
        }
        let wantsBall = text.contains("мяч") || text.contains("ball")
            || (!text.contains("пальм") && !text.contains("palm"))
        if wantsBall {
            let radius: CGFloat = 36
            ctx.setFillColor(CGColor(red: color.0, green: color.1, blue: color.2, alpha: 1))
            ctx.fillEllipse(in: CGRect(x: ballX - radius, y: ballY - radius, width: radius * 2, height: radius * 2))
            ctx.setFillColor(CGColor(red: 1, green: 1, blue: 1, alpha: 0.8))
            ctx.fillEllipse(in: CGRect(x: ballX - 8, y: ballY + 8, width: 14, height: 10))
        }
        ctx.restoreGState()
        if wantsSun {
            ctx.setFillColor(CGColor(red: 1, green: 0.90, blue: 0.32, alpha: 1))
            ctx.fillEllipse(in: CGRect(x: w * 0.46, y: h * 0.78, width: 120, height: 120))
        }
        guard let image = ctx.makeImage() else {
            throw CocoaError(.fileWriteUnknown)
        }
        let rep = NSBitmapImageRep(cgImage: image)
        guard let data = rep.representation(using: .jpeg, properties: [.compressionFactor: 0.85]) else {
            throw CocoaError(.fileWriteUnknown)
        }
        try data.write(to: url)
    }

    static func paintPalm(_ ctx: CGContext, x: CGFloat, ground: CGFloat, sway: CGFloat) {
        ctx.setStrokeColor(CGColor(red: 0.45, green: 0.28, blue: 0.14, alpha: 1))
        ctx.setLineWidth(12)
        ctx.setLineCap(.round)
        ctx.move(to: CGPoint(x: x, y: ground))
        ctx.addQuadCurve(to: CGPoint(x: x + sway, y: ground + 220), control: CGPoint(x: x - 20, y: ground + 100))
        ctx.strokePath()
        ctx.setFillColor(CGColor(red: 0.12, green: 0.48, blue: 0.24, alpha: 1))
        for turn in 0..<6 {
            ctx.saveGState()
            ctx.translateBy(x: x + sway, y: ground + 220)
            ctx.rotate(by: CGFloat(turn) * .pi / 3 + sway / 40)
            ctx.fillEllipse(in: CGRect(x: 0, y: -12, width: 90, height: 22))
            ctx.restoreGState()
        }
    }
}
