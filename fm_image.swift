import AppKit
import Foundation
import ImagePlayground

@main
struct FMImage {
    static func main() async {
        let args = CommandLine.arguments
        guard args.count >= 3 else {
            fputs("usage: fm-image OUT.jpg PROMPT...\n", stderr)
            exit(2)
        }
        let out = URL(fileURLWithPath: args[1])
        let prompt = args.dropFirst(2).joined(separator: " ")
        if let made = try? await playground(prompt: prompt, out: out) {
            print(made)
            return
        }
        do {
            try draw(prompt: prompt, to: out)
            print(out.path)
        } catch {
            fputs("\(error)\n", stderr)
            exit(1)
        }
    }

    static func playground(prompt: String, out: URL) async throws -> String {
        let creator = try await ImageCreator()
        let styles = creator.availableStyles
        let style = styles.first(where: { $0 == .illustration }) ?? styles.first ?? .illustration
        for try await image in creator.images(
            for: [ImagePlaygroundConcept.text(prompt)],
            style: style,
            limit: 1
        ) {
            let rep = NSBitmapImageRep(cgImage: image.cgImage)
            guard let data = rep.representation(using: .jpeg, properties: [.compressionFactor: 0.92]) else {
                throw CocoaError(.fileWriteUnknown)
            }
            try data.write(to: out)
            return out.path
        }
        throw CocoaError(.fileWriteUnknown)
    }

    static func draw(prompt: String, to url: URL) throws {
        let width = 1280
        let height = 720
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
        let scene = Scene.parse(prompt)
        if scene.beach {
            paintBeach(ctx, width: width, height: height, scene: scene)
        } else if scene.cats > 0 || scene.dogs > 0 {
            paintPets(ctx, width: width, height: height, cats: scene.cats, dogs: scene.dogs, seed: scene.seed)
        } else {
            paintCard(ctx, width: width, height: height, prompt: prompt)
        }
        guard let image = ctx.makeImage() else {
            throw CocoaError(.fileWriteUnknown)
        }
        let rep = NSBitmapImageRep(cgImage: image)
        guard let data = rep.representation(using: .jpeg, properties: [.compressionFactor: 0.92]) else {
            throw CocoaError(.fileWriteUnknown)
        }
        try FileManager.default.createDirectory(
            at: url.deletingLastPathComponent(),
            withIntermediateDirectories: true
        )
        try data.write(to: url)
    }

    static func fill(_ ctx: CGContext, _ color: CGColor, _ rect: CGRect) {
        ctx.setFillColor(color)
        ctx.fill(rect)
    }

    static func gradient(_ ctx: CGContext, colors: [CGColor], from: CGPoint, to: CGPoint) {
        let space = CGColorSpaceCreateDeviceRGB()
        guard let gradient = CGGradient(
            colorsSpace: space,
            colors: colors as CFArray,
            locations: nil
        ) else {
            return
        }
        ctx.drawLinearGradient(gradient, start: from, end: to, options: [])
    }

    struct Scene {
        var palms = 0
        var balls = 0
        var umbrellas = 0
        var cats = 0
        var dogs = 0
        var beach = false
        var seed: UInt64 = 0
        var ballRed: CGFloat = 0.90
        var ballGreen: CGFloat = 0.22
        var ballBlue: CGFloat = 0.24

        static func parse(_ prompt: String) -> Scene {
            let text = prompt.lowercased().replacingOccurrences(of: "ё", with: "е")
            var scene = Scene()
            scene.seed = fnv(text)
            let color = ballColor(text)
            scene.ballRed = color.0
            scene.ballGreen = color.1
            scene.ballBlue = color.2
            scene.palms = max(tally(text, stem: "пальм", bare: 3), tally(text, stem: "palm", bare: 3))
            scene.balls = max(tally(text, stem: "мяч", bare: 1), tally(text, stem: "ball", bare: 1))
            scene.umbrellas = max(tally(text, stem: "зонт", bare: 1), tally(text, stem: "umbrella", bare: 1))
            scene.cats = max(tally(text, stem: "кош", bare: 1), tally(text, stem: "cat", bare: 1))
            if scene.cats == 0 {
                scene.cats = tally(text, stem: "кот", bare: 1)
            }
            scene.dogs = max(tally(text, stem: "собак", bare: 1), tally(text, stem: "dog", bare: 1))
            scene.beach = text.contains("пляж") || text.contains("beach") || text.contains("море")
                || text.contains("sea") || scene.palms > 0 || (scene.balls > 0 && text.contains("мор"))
            return scene
        }
    }

    static func fnv(_ text: String) -> UInt64 {
        var hash: UInt64 = 1469598103934665603
        for byte in text.utf8 {
            hash ^= UInt64(byte)
            hash &*= 1099511628211
        }
        return hash
    }

    static func unit(_ seed: UInt64, _ index: Int) -> CGFloat {
        var mixed = seed &+ UInt64(index) &* 0x9E3779B97F4A7C15
        mixed ^= mixed >> 30
        mixed &*= 0xBF58476D1CE4E5B9
        mixed ^= mixed >> 27
        return CGFloat(mixed % 1000) / 1000
    }

    static func tally(_ text: String, stem: String, bare: Int) -> Int {
        let words = [
            ("десять", 10), ("девять", 9), ("восемь", 8), ("семь", 7), ("шесть", 6),
            ("пять", 5), ("четыре", 4), ("три", 3), ("две", 2), ("два", 2),
            ("одна", 1), ("одну", 1), ("один", 1),
        ]
        var found = false
        var numbered = 0
        var plain = 0
        var search = text.startIndex
        while let range = text.range(of: stem, range: search..<text.endIndex) {
            found = true
            let start = text.index(range.lowerBound, offsetBy: -24, limitedBy: text.startIndex) ?? text.startIndex
            let prefix = String(text[start..<range.lowerBound])
            if let digits = prefix.range(of: #"\d+"#, options: .regularExpression) {
                let value = Int(prefix[digits]) ?? bare
                numbered = max(numbered, min(12, max(1, value)))
            } else if let pair = words.first(where: { prefix.contains($0.0) }) {
                numbered = max(numbered, pair.1)
            } else {
                plain = bare
            }
            search = range.upperBound
        }
        if !found {
            return 0
        }
        return numbered > 0 ? numbered : plain
    }

    static func paintBeach(_ ctx: CGContext, width: Int, height: Int, scene: Scene) {
        let w = CGFloat(width)
        let h = CGFloat(height)
        gradient(
            ctx,
            colors: [
                CGColor(red: 0.36, green: 0.66, blue: 0.95, alpha: 1),
                CGColor(red: 0.73, green: 0.88, blue: 0.98, alpha: 1),
            ],
            from: CGPoint(x: 0, y: h),
            to: CGPoint(x: 0, y: h * 0.42)
        )
        fill(ctx, CGColor(red: 0.10, green: 0.45, blue: 0.72, alpha: 1), CGRect(x: 0, y: h * 0.30, width: w, height: h * 0.24))
        gradient(
            ctx,
            colors: [
                CGColor(red: 0.16, green: 0.55, blue: 0.78, alpha: 1),
                CGColor(red: 0.08, green: 0.38, blue: 0.66, alpha: 1),
            ],
            from: CGPoint(x: 0, y: h * 0.54),
            to: CGPoint(x: 0, y: h * 0.30)
        )
        gradient(
            ctx,
            colors: [
                CGColor(red: 0.95, green: 0.86, blue: 0.62, alpha: 1),
                CGColor(red: 0.86, green: 0.72, blue: 0.42, alpha: 1),
            ],
            from: CGPoint(x: 0, y: h * 0.32),
            to: CGPoint(x: 0, y: 0)
        )
        let sunX = w * (0.08 + 0.78 * unit(scene.seed, 1))
        ctx.setFillColor(CGColor(red: 1.0, green: 0.90, blue: 0.35, alpha: 1))
        ctx.fillEllipse(in: CGRect(x: sunX, y: h * (0.62 + 0.12 * unit(scene.seed, 2)), width: 110, height: 110))
        ctx.setStrokeColor(CGColor(red: 0.95, green: 0.97, blue: 1, alpha: 0.85))
        ctx.setLineWidth(4)
        let waveShift = 40 * unit(scene.seed, 3)
        for index in 0..<3 {
            let base = h * (0.40 - CGFloat(index) * 0.045)
            ctx.move(to: CGPoint(x: 0, y: base))
            var x: CGFloat = 0
            while x <= w {
                ctx.addQuadCurve(
                    to: CGPoint(x: x + 80, y: base),
                    control: CGPoint(x: x + 40, y: base + (index % 2 == 0 ? 14 : -10) + waveShift * 0.15)
                )
                x += 80
            }
            ctx.strokePath()
        }
        let palmCount = scene.palms
        if palmCount > 0 {
            let scale = min(1, 4.2 / CGFloat(palmCount))
            for index in 0..<palmCount {
                let span = w - 80
                let slot = (CGFloat(index) + 0.5) / CGFloat(palmCount)
                let x = 40 + span * slot
                paintPalm(ctx, x: x, ground: h * 0.16, scale: scale, sway: (unit(scene.seed, 10 + index) - 0.5) * 36)
            }
        }
        if scene.balls > 0 {
            let ballCount = scene.balls
            for index in 0..<ballCount {
                let x = w * (0.15 + 0.7 * (CGFloat(index) + 0.5) / CGFloat(ballCount))
                paintBall(ctx, x: x, y: h * 0.40, radius: 28, red: scene.ballRed, green: scene.ballGreen, blue: scene.ballBlue)
            }
        }
        if scene.umbrellas > 0 {
            for index in 0..<scene.umbrellas {
                let x = w * (0.2 + 0.6 * unit(scene.seed, 40 + index))
                paintUmbrella(ctx, x: x, ground: h * 0.08)
            }
        }
    }

    static func paintPalm(_ ctx: CGContext, x: CGFloat, ground: CGFloat, scale: CGFloat, sway: CGFloat) {
        ctx.setLineWidth(max(6, 14 * scale))
        ctx.setStrokeColor(CGColor(red: 0.45, green: 0.28, blue: 0.14, alpha: 1))
        ctx.setLineCap(.round)
        let top = ground + 300 * scale
        ctx.move(to: CGPoint(x: x, y: ground))
        ctx.addQuadCurve(
            to: CGPoint(x: x + sway, y: top),
            control: CGPoint(x: x - 28 * scale, y: ground + 140 * scale)
        )
        ctx.strokePath()
        ctx.setFillColor(CGColor(red: 0.12, green: 0.48, blue: 0.24, alpha: 1))
        for turn in 0..<6 {
            ctx.saveGState()
            ctx.translateBy(x: x + sway, y: top)
            ctx.rotate(by: CGFloat(turn) * .pi / 3)
            ctx.fillEllipse(in: CGRect(x: 0, y: -12 * scale, width: 100 * scale, height: 24 * scale))
            ctx.restoreGState()
        }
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
        return (0.90, 0.22, 0.24)
    }

    static func paintBall(_ ctx: CGContext, x: CGFloat, y: CGFloat, radius: CGFloat, red: CGFloat, green: CGFloat, blue: CGFloat) {
        ctx.setFillColor(CGColor(red: red, green: green, blue: blue, alpha: 1))
        ctx.fillEllipse(in: CGRect(x: x - radius, y: y - radius, width: radius * 2, height: radius * 2))
        ctx.setStrokeColor(CGColor(red: 1, green: 1, blue: 1, alpha: 0.9))
        ctx.setLineWidth(3)
        ctx.strokeEllipse(in: CGRect(x: x - radius * 0.55, y: y - radius * 0.2, width: radius, height: radius * 0.7))
    }

    static func paintUmbrella(_ ctx: CGContext, x: CGFloat, ground: CGFloat) {
        ctx.setFillColor(CGColor(red: 0.90, green: 0.25, blue: 0.28, alpha: 1))
        ctx.move(to: CGPoint(x: x - 36, y: ground + 70))
        ctx.addLine(to: CGPoint(x: x + 36, y: ground + 70))
        ctx.addLine(to: CGPoint(x: x, y: ground + 118))
        ctx.closePath()
        ctx.fillPath()
        ctx.setStrokeColor(CGColor(red: 0.35, green: 0.22, blue: 0.12, alpha: 1))
        ctx.setLineWidth(4)
        ctx.move(to: CGPoint(x: x, y: ground))
        ctx.addLine(to: CGPoint(x: x, y: ground + 70))
        ctx.strokePath()
    }

    static func paintPets(_ ctx: CGContext, width: Int, height: Int, cats: Int, dogs: Int, seed: UInt64) {
        let w = CGFloat(width)
        let h = CGFloat(height)
        gradient(
            ctx,
            colors: [
                CGColor(red: 0.55, green: 0.78, blue: 0.96, alpha: 1),
                CGColor(red: 0.86, green: 0.93, blue: 0.98, alpha: 1),
            ],
            from: CGPoint(x: 0, y: h),
            to: CGPoint(x: 0, y: h * 0.35)
        )
        gradient(
            ctx,
            colors: [
                CGColor(red: 0.45, green: 0.72, blue: 0.38, alpha: 1),
                CGColor(red: 0.62, green: 0.78, blue: 0.40, alpha: 1),
            ],
            from: CGPoint(x: 0, y: h * 0.42),
            to: CGPoint(x: 0, y: 0)
        )
        let sunX = w * (0.08 + 0.75 * unit(seed, 4))
        ctx.setFillColor(CGColor(red: 1, green: 0.92, blue: 0.45, alpha: 1))
        ctx.fillEllipse(in: CGRect(x: sunX, y: h * 0.74, width: 90, height: 90))
        let total = max(1, cats + dogs)
        let scale: CGFloat = total <= 2 ? 1 : min(1, 3.2 / CGFloat(total))
        var slot = 0
        for _ in 0..<cats {
            let x = w * (CGFloat(slot) + 0.5) / CGFloat(total)
            paintCat(ctx, cx: x, ground: h * 0.16 * scale + h * 0.08)
            slot += 1
        }
        for _ in 0..<dogs {
            let x = w * (CGFloat(slot) + 0.5) / CGFloat(total)
            paintDog(ctx, cx: x, ground: h * 0.12)
            slot += 1
        }
    }

    static func paintCat(_ ctx: CGContext, cx: CGFloat, ground: CGFloat) {
        let orange = CGColor(red: 0.95, green: 0.58, blue: 0.22, alpha: 1)
        let dark = CGColor(red: 0.85, green: 0.42, blue: 0.12, alpha: 1)
        ctx.setStrokeColor(orange)
        ctx.setLineWidth(16)
        ctx.setLineCap(.round)
        ctx.move(to: CGPoint(x: cx - 70, y: ground + 90))
        ctx.addQuadCurve(
            to: CGPoint(x: cx - 150, y: ground + 170),
            control: CGPoint(x: cx - 160, y: ground + 50)
        )
        ctx.strokePath()
        ctx.setFillColor(orange)
        ctx.fillEllipse(in: CGRect(x: cx - 100, y: ground + 36, width: 200, height: 120))
        ctx.fillEllipse(in: CGRect(x: cx - 58, y: ground + 120, width: 116, height: 104))
        ctx.move(to: CGPoint(x: cx - 48, y: ground + 200))
        ctx.addLine(to: CGPoint(x: cx - 20, y: ground + 250))
        ctx.addLine(to: CGPoint(x: cx + 4, y: ground + 196))
        ctx.closePath()
        ctx.move(to: CGPoint(x: cx + 44, y: ground + 200))
        ctx.addLine(to: CGPoint(x: cx + 16, y: ground + 250))
        ctx.addLine(to: CGPoint(x: cx - 8, y: ground + 196))
        ctx.closePath()
        ctx.fillPath()
        ctx.setFillColor(CGColor(red: 0.98, green: 0.72, blue: 0.74, alpha: 1))
        ctx.move(to: CGPoint(x: cx - 36, y: ground + 206))
        ctx.addLine(to: CGPoint(x: cx - 20, y: ground + 236))
        ctx.addLine(to: CGPoint(x: cx - 4, y: ground + 204))
        ctx.closePath()
        ctx.move(to: CGPoint(x: cx + 32, y: ground + 206))
        ctx.addLine(to: CGPoint(x: cx + 16, y: ground + 236))
        ctx.addLine(to: CGPoint(x: cx, y: ground + 204))
        ctx.closePath()
        ctx.fillPath()
        ctx.setFillColor(CGColor(red: 0.98, green: 0.90, blue: 0.78, alpha: 1))
        ctx.fillEllipse(in: CGRect(x: cx - 28, y: ground + 128, width: 56, height: 36))
        eye(ctx, x: cx - 22, y: ground + 176)
        eye(ctx, x: cx + 22, y: ground + 176)
        ctx.setFillColor(CGColor(red: 0.92, green: 0.45, blue: 0.52, alpha: 1))
        ctx.move(to: CGPoint(x: cx - 7, y: ground + 162))
        ctx.addLine(to: CGPoint(x: cx + 7, y: ground + 162))
        ctx.addLine(to: CGPoint(x: cx, y: ground + 152))
        ctx.closePath()
        ctx.fillPath()
        ctx.setStrokeColor(dark)
        ctx.setLineWidth(2)
        for side in [-1.0, 1.0] {
            let sx = cx + CGFloat(side) * 10
            ctx.move(to: CGPoint(x: sx, y: ground + 156))
            ctx.addLine(to: CGPoint(x: sx + CGFloat(side) * 48, y: ground + 164))
            ctx.move(to: CGPoint(x: sx, y: ground + 150))
            ctx.addLine(to: CGPoint(x: sx + CGFloat(side) * 48, y: ground + 146))
            ctx.strokePath()
        }
        ctx.setFillColor(orange)
        ctx.fillEllipse(in: CGRect(x: cx - 28, y: ground + 8, width: 28, height: 22))
        ctx.fillEllipse(in: CGRect(x: cx + 2, y: ground + 8, width: 28, height: 22))
    }

    static func paintDog(_ ctx: CGContext, cx: CGFloat, ground: CGFloat) {
        let brown = CGColor(red: 0.62, green: 0.40, blue: 0.22, alpha: 1)
        let dark = CGColor(red: 0.42, green: 0.26, blue: 0.14, alpha: 1)
        let cream = CGColor(red: 0.93, green: 0.82, blue: 0.66, alpha: 1)
        ctx.setStrokeColor(dark)
        ctx.setLineWidth(16)
        ctx.setLineCap(.round)
        ctx.move(to: CGPoint(x: cx + 80, y: ground + 100))
        ctx.addQuadCurve(
            to: CGPoint(x: cx + 150, y: ground + 190),
            control: CGPoint(x: cx + 170, y: ground + 80)
        )
        ctx.strokePath()
        ctx.setFillColor(brown)
        ctx.fillEllipse(in: CGRect(x: cx - 120, y: ground + 40, width: 230, height: 130))
        ctx.fillEllipse(in: CGRect(x: cx - 20, y: ground + 130, width: 130, height: 120))
        ctx.setFillColor(dark)
        ctx.fillEllipse(in: CGRect(x: cx - 36, y: ground + 150, width: 42, height: 78))
        ctx.fillEllipse(in: CGRect(x: cx + 62, y: ground + 150, width: 42, height: 78))
        ctx.setFillColor(cream)
        ctx.fillEllipse(in: CGRect(x: cx + 18, y: ground + 136, width: 70, height: 52))
        eye(ctx, x: cx + 28, y: ground + 196)
        eye(ctx, x: cx + 72, y: ground + 196)
        ctx.setFillColor(CGColor(red: 0.18, green: 0.12, blue: 0.10, alpha: 1))
        ctx.fillEllipse(in: CGRect(x: cx + 44, y: ground + 156, width: 18, height: 14))
        ctx.setFillColor(CGColor(red: 0.90, green: 0.45, blue: 0.48, alpha: 1))
        ctx.fillEllipse(in: CGRect(x: cx + 46, y: ground + 128, width: 16, height: 22))
        ctx.setFillColor(brown)
        ctx.fillEllipse(in: CGRect(x: cx - 10, y: ground + 6, width: 32, height: 24))
        ctx.fillEllipse(in: CGRect(x: cx + 36, y: ground + 6, width: 32, height: 24))
    }

    static func eye(_ ctx: CGContext, x: CGFloat, y: CGFloat) {
        ctx.setFillColor(CGColor(red: 1, green: 1, blue: 1, alpha: 1))
        ctx.fillEllipse(in: CGRect(x: x - 11, y: y - 11, width: 22, height: 22))
        ctx.setFillColor(CGColor(red: 0.12, green: 0.12, blue: 0.14, alpha: 1))
        ctx.fillEllipse(in: CGRect(x: x - 5, y: y - 5, width: 10, height: 10))
    }

    static func paintCard(_ ctx: CGContext, width: Int, height: Int, prompt: String) {
        let w = CGFloat(width)
        let h = CGFloat(height)
        let seed = fnv(prompt)
        gradient(
            ctx,
            colors: [
                CGColor(red: 0.15 + 0.35 * unit(seed, 1), green: 0.25 + 0.3 * unit(seed, 2), blue: 0.45, alpha: 1),
                CGColor(red: 0.35, green: 0.45 + 0.3 * unit(seed, 3), blue: 0.55 + 0.3 * unit(seed, 4), alpha: 1),
            ],
            from: CGPoint(x: 0, y: h),
            to: CGPoint(x: 0, y: 0)
        )
        ctx.setFillColor(CGColor(red: 0.98, green: 0.86, blue: 0.35, alpha: 1))
        ctx.fillEllipse(in: CGRect(x: w * 0.72, y: h * 0.68, width: 90, height: 90))
        let graphics = NSGraphicsContext(cgContext: ctx, flipped: false)
        NSGraphicsContext.current = graphics
        let style = NSMutableParagraphStyle()
        style.alignment = .center
        let attrs: [NSAttributedString.Key: Any] = [
            .font: NSFont.systemFont(ofSize: 42, weight: .medium),
            .foregroundColor: NSColor.white,
            .paragraphStyle: style,
        ]
        (prompt as NSString).draw(
            in: CGRect(x: 80, y: h * 0.32, width: w - 160, height: h * 0.28),
            withAttributes: attrs
        )
        NSGraphicsContext.current = nil
    }
}
