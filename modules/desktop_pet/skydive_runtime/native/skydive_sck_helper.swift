// Adapted from MiG-NJU/MiniSkydive (app/Sources/MiniSkydiveKit/Capture/ScreenCaptureEngine.swift)
// Licensed under the Apache License, Version 2.0.
// Modifications for Cortex Skydive Runtime:
// - Packaged as a standalone macOS 14+ CLI helper (`--stream` and `--once`) communicating
//   with Python over length-prefixed binary stdout packets (JSON metadata + JPEG bytes).
// - Supports `--exclude-pids` so Cortex pet & overlay windows are excluded at the OS compositor level.

import AppKit
import CoreGraphics
import CoreImage
import CoreMedia
import CoreVideo
import Foundation
import ImageIO
import ScreenCaptureKit
import UniformTypeIdentifiers

struct CapturedFrameMeta: Encodable {
    let sequence: UInt32
    let displayId: Int
    let width: Int
    let height: Int
    let changedRect: [Int]
    let changeRatio: Double
    let timestamp: Double
}

final class FrameDiffEstimator {
    private let gridW = 64
    private let gridH = 36
    private var previousLuma: [UInt8]?

    func reset() {
        previousLuma = nil
    }

    func changedMetrics(for cgImage: CGImage, frameWidth: Int, frameHeight: Int) -> (rect: [Int], ratio: Double) {
        guard frameWidth > 0, frameHeight > 0 else { return ([0, 0, 0, 0], 0.0) }
        let sample = Self.downsampleGrayscale(cgImage, width: gridW, height: gridH)
        defer { previousLuma = sample }
        guard let prev = previousLuma, prev.count == sample.count else {
            return ([0, 0, frameWidth, frameHeight], 1.0)
        }
        return Self.computeChangedMetrics(
            previous: prev,
            current: sample,
            gridWidth: gridW,
            gridHeight: gridH,
            frameWidth: frameWidth,
            frameHeight: frameHeight
        )
    }

    static func computeChangedMetrics(
        previous: [UInt8],
        current: [UInt8],
        gridWidth: Int,
        gridHeight: Int,
        frameWidth: Int,
        frameHeight: Int,
        pixelThreshold: Int = 15,
        skipMenuBarRow: Bool = true
    ) -> (rect: [Int], ratio: Double) {
        guard previous.count == current.count, previous.count == gridWidth * gridHeight else {
            return ([0, 0, frameWidth, frameHeight], 1.0)
        }
        var minX = gridWidth
        var minY = gridHeight
        var maxX = -1
        var maxY = -1
        var changedCount = 0
        let startY = (skipMenuBarRow && gridHeight > 4) ? 1 : 0

        for y in startY..<gridHeight {
            let row = y * gridWidth
            for x in 0..<gridWidth {
                let diff = abs(Int(current[row + x]) - Int(previous[row + x]))
                if diff >= pixelThreshold {
                    changedCount += 1
                    if x < minX { minX = x }
                    if x > maxX { maxX = x }
                    if y < minY { minY = y }
                    if y > maxY { maxY = y }
                }
            }
        }

        if changedCount == 0 || maxX < minX || maxY < minY {
            return ([0, 0, 0, 0], 0.0)
        }
        let totalCells = max(1, (gridHeight - startY) * gridWidth)
        let ratio = min(1.0, Double(changedCount) / Double(totalCells))
        let scaleX = Double(frameWidth) / Double(gridWidth)
        let scaleY = Double(frameHeight) / Double(gridHeight)
        let rx = max(0, Int(floor(Double(minX) * scaleX)))
        let ry = max(0, Int(floor(Double(minY) * scaleY)))
        let rw = min(frameWidth - rx, max(1, Int(ceil(Double(maxX - minX + 1) * scaleX))))
        let rh = min(frameHeight - ry, max(1, Int(ceil(Double(maxY - minY + 1) * scaleY))))
        return ([rx, ry, rw, rh], ratio)
    }

    private static func downsampleGrayscale(_ image: CGImage, width: Int, height: Int) -> [UInt8] {
        var bytes = [UInt8](repeating: 0, count: width * height)
        let colorSpace = CGColorSpaceCreateDeviceGray()
        bytes.withUnsafeMutableBytes { buf in
            if let ctx = CGContext(
                data: buf.baseAddress,
                width: width,
                height: height,
                bitsPerComponent: 8,
                bytesPerRow: width,
                space: colorSpace,
                bitmapInfo: CGImageAlphaInfo.none.rawValue
            ) {
                ctx.interpolationQuality = .low
                ctx.draw(image, in: CGRect(x: 0, y: 0, width: width, height: height))
            }
        }
        return bytes
    }
}

func writeFramedPacket(meta: CapturedFrameMeta, jpeg: Data) {
    let encoder = JSONEncoder()
    guard let metaData = try? encoder.encode(meta) else { return }
    var metaLen = UInt32(metaData.count).bigEndian
    var jpegLen = UInt32(jpeg.count).bigEndian
    var packet = Data()
    packet.reserveCapacity(8 + metaData.count + jpeg.count)
    withUnsafeBytes(of: &metaLen) { packet.append(contentsOf: $0) }
    packet.append(metaData)
    withUnsafeBytes(of: &jpegLen) { packet.append(contentsOf: $0) }
    packet.append(jpeg)
    FileHandle.standardOutput.write(packet)
}

func scaledDimensions(width: Int, height: Int, maxEdge: Int) -> (Int, Int) {
    guard width > 0, height > 0 else { return (1280, 800) }
    let longest = max(width, height)
    if longest <= maxEdge {
        return (width & ~1, height & ~1)
    }
    let ratio = Double(maxEdge) / Double(longest)
    let w = max(2, Int(round(Double(width) * ratio)) & ~1)
    let h = max(2, Int(round(Double(height) * ratio)) & ~1)
    return (w, h)
}

func encodeJPEG(_ image: CGImage, quality: CGFloat) -> Data? {
    let data = NSMutableData()
    guard let dest = CGImageDestinationCreateWithData(data, UTType.jpeg.identifier as CFString, 1, nil) else {
        return nil
    }
    let opts = [kCGImageDestinationLossyCompressionQuality: quality] as CFDictionary
    CGImageDestinationAddImage(dest, image, opts)
    guard CGImageDestinationFinalize(dest) else { return nil }
    return data as Data
}

@available(macOS 14.0, *)
final class SCKHelper: NSObject, SCStreamOutput, SCStreamDelegate {
    private let sampleQueue = DispatchQueue(label: "ai.cortex.skydive.sck", qos: .userInitiated)
    private let ciContext = CIContext(options: [.useSoftwareRenderer: false])
    private let diffEstimator = FrameDiffEstimator()
    private let writeLock = NSLock()

    private var stream: SCStream?
    private var cachedFilter: SCContentFilter?
    private var cachedConfig: SCStreamConfiguration?
    private var activeDisplayId: CGDirectDisplayID = CGMainDisplayID()
    private var sequence: UInt32 = 0
    private var hasEmittedFirstFrame = false
    private var lastEmitTime: CFAbsoluteTime = 0

    let maxEdge: Int
    let jpegQuality: CGFloat
    let minIntervalSeconds: CFAbsoluteTime
    let heartbeatSeconds: CFAbsoluteTime
    let excludePids: Set<pid_t>

    init(maxEdge: Int, jpegQuality: CGFloat, fps: Double, excludePids: Set<pid_t>) {
        self.maxEdge = max(320, maxEdge)
        self.jpegQuality = max(0.35, min(0.95, jpegQuality))
        self.minIntervalSeconds = max(0.08, 1.0 / max(1.0, min(15.0, fps)))
        self.heartbeatSeconds = 2.0
        self.excludePids = excludePids
        super.init()
    }

    private func buildFilterAndConfig() async throws -> (SCContentFilter, SCStreamConfiguration, CGDirectDisplayID) {
        let content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: true)
        let mainId = CGMainDisplayID()
        guard let display = content.displays.first(where: { $0.displayID == mainId }) ?? content.displays.first else {
            throw NSError(domain: "SCKHelper", code: 1, userInfo: [NSLocalizedDescriptionKey: "No active display"])
        }
        let myPid = ProcessInfo.processInfo.processIdentifier
        var pids = excludePids
        pids.insert(myPid)
        let excludedApps = content.applications.filter { pids.contains($0.processID) }
        let filter = SCContentFilter(display: display, excludingApplications: excludedApps, exceptingWindows: [])
        let cfg = SCStreamConfiguration()
        let (outW, outH) = scaledDimensions(width: display.width, height: display.height, maxEdge: maxEdge)
        cfg.width = outW
        cfg.height = outH
        cfg.pixelFormat = kCVPixelFormatType_32BGRA
        cfg.minimumFrameInterval = CMTime(value: 1, timescale: CMTimeScale(max(1, Int(round(1.0 / minIntervalSeconds)))))
        cfg.queueDepth = 3
        cfg.showsCursor = false
        return (filter, cfg, display.displayID)
    }

    func captureOnce() async throws {
        let (filter, cfg, displayId) = try await buildFilterAndConfig()
        let cgImage = try await SCScreenshotManager.captureImage(contentFilter: filter, configuration: cfg)
        guard let jpeg = encodeJPEG(cgImage, quality: jpegQuality) else {
            throw NSError(domain: "SCKHelper", code: 2, userInfo: [NSLocalizedDescriptionKey: "JPEG encode failed"])
        }
        let meta = CapturedFrameMeta(
            sequence: 1,
            displayId: Int(displayId),
            width: cgImage.width,
            height: cgImage.height,
            changedRect: [0, 0, cgImage.width, cgImage.height],
            changeRatio: 1.0,
            timestamp: Date().timeIntervalSince1970
        )
        writeFramedPacket(meta: meta, jpeg: jpeg)
    }

    private func commitFreshPacket(jpeg: Data, width: Int, height: Int) {
        let now = CFAbsoluteTimeGetCurrent()
        writeLock.lock()
        lastEmitTime = now
        hasEmittedFirstFrame = true
        sequence &+= 1
        let meta = CapturedFrameMeta(
            sequence: sequence,
            displayId: Int(activeDisplayId),
            width: width,
            height: height,
            changedRect: [0, 0, width, height],
            changeRatio: 1.0,
            timestamp: Date().timeIntervalSince1970
        )
        writeFramedPacket(meta: meta, jpeg: jpeg)
        writeLock.unlock()
    }

    func emitFreshFrameFromStream() async {
        guard let filter = cachedFilter, let cfg = cachedConfig else { return }
        do {
            let cgImage = try await SCScreenshotManager.captureImage(contentFilter: filter, configuration: cfg)
            guard let jpeg = encodeJPEG(cgImage, quality: jpegQuality) else { return }
            commitFreshPacket(jpeg: jpeg, width: cgImage.width, height: cgImage.height)
        } catch {
            fputs("SCK_FRESH_ERROR: \(error.localizedDescription)\n", stderr)
        }
    }

    func runStream() async throws {
        let (filter, cfg, displayId) = try await buildFilterAndConfig()
        self.cachedFilter = filter
        self.cachedConfig = cfg
        self.activeDisplayId = displayId
        diffEstimator.reset()
        hasEmittedFirstFrame = false
        let scStream = SCStream(filter: filter, configuration: cfg, delegate: self)
        try scStream.addStreamOutput(self, type: .screen, sampleHandlerQueue: sampleQueue)
        try await scStream.startCapture()
        self.stream = scStream

        let readerThread = Thread { [weak self] in
            while let line = readLine(strippingNewline: true) {
                let cmd = line.trimmingCharacters(in: .whitespacesAndNewlines).uppercased()
                if cmd == "FRESH" {
                    guard let strongSelf = self else { return }
                    Task {
                        await strongSelf.emitFreshFrameFromStream()
                    }
                } else if cmd == "STOP" || cmd == "QUIT" {
                    break
                }
            }
            if let s = self?.stream {
                let sem = DispatchSemaphore(value: 0)
                Task {
                    try? await s.stopCapture()
                    sem.signal()
                }
                _ = sem.wait(timeout: .now() + 0.5)
            }
            exit(0)
        }
        readerThread.name = "skydive-sck-stdin"
        readerThread.start()

        // Block forever until terminated via SIGTERM/SIGINT or STOP command
        while true {
            try await Task.sleep(nanoseconds: 500_000_000)
        }
    }

    func stream(_ stream: SCStream, didOutputSampleBuffer sampleBuffer: CMSampleBuffer, of type: SCStreamOutputType) {
        autoreleasepool {
            guard type == .screen, sampleBuffer.isValid else { return }
            if let attachments = CMSampleBufferGetSampleAttachmentsArray(sampleBuffer, createIfNecessary: false) as? [[SCStreamFrameInfo: Any]],
               let statusRaw = attachments.first?[.status] as? Int,
               let status = SCFrameStatus(rawValue: statusRaw),
               status != .complete {
                return
            }
            let now = CFAbsoluteTimeGetCurrent()
            writeLock.lock()
            let tooSoon = (now - lastEmitTime) < minIntervalSeconds
            writeLock.unlock()
            if tooSoon { return }
            guard let pixelBuffer = CMSampleBufferGetImageBuffer(sampleBuffer) else { return }
            let ciImage = CIImage(cvPixelBuffer: pixelBuffer)
            let rect = ciImage.extent
            guard rect.width > 0, rect.height > 0,
                  let cgImage = ciContext.createCGImage(ciImage, from: rect) else { return }

            let w = cgImage.width
            let h = cgImage.height
            let metrics = diffEstimator.changedMetrics(for: cgImage, frameWidth: w, frameHeight: h)
            writeLock.lock()
            let isFirst = !hasEmittedFirstFrame
            let lastEmit = lastEmitTime
            writeLock.unlock()
            let hasChange = metrics.ratio >= 0.004
            if !isFirst && !hasChange && (now - lastEmit) < heartbeatSeconds {
                return
            }
            guard let jpeg = encodeJPEG(cgImage, quality: jpegQuality) else { return }

            writeLock.lock()
            lastEmitTime = now
            hasEmittedFirstFrame = true
            sequence &+= 1
            let meta = CapturedFrameMeta(
                sequence: sequence,
                displayId: Int(activeDisplayId),
                width: w,
                height: h,
                changedRect: hasChange ? metrics.rect : [0, 0, 0, 0],
                changeRatio: hasChange ? metrics.ratio : 0.0,
                timestamp: Date().timeIntervalSince1970
            )
            writeFramedPacket(meta: meta, jpeg: jpeg)
            writeLock.unlock()
        }
    }

    func stream(_ stream: SCStream, didStopWithError error: Error) {
        writeLock.lock()
        fputs("SCK_ERROR: \(error.localizedDescription)\n", stderr)
        writeLock.unlock()
        exit(2)
    }
}

@main
struct MainEntry {
    static func main() async {
        signal(SIGTERM) { _ in exit(0) }
        signal(SIGINT) { _ in exit(0) }
        let args = CommandLine.arguments
        var mode = "stream"
        var maxEdge = 1280
        var quality: CGFloat = 0.68
        var fps = 5.0
        var excludePids = Set<pid_t>()

        var i = 1
        while i < args.count {
            let a = args[i]
            if a == "--once" {
                mode = "once"
            } else if a == "--stream" {
                mode = "stream"
            } else if a == "--max-edge", i + 1 < args.count {
                maxEdge = Int(args[i + 1]) ?? maxEdge
                i += 1
            } else if a == "--quality", i + 1 < args.count {
                quality = CGFloat(Double(args[i + 1]) ?? Double(quality))
                i += 1
            } else if a == "--fps", i + 1 < args.count {
                fps = Double(args[i + 1]) ?? fps
                i += 1
            } else if a == "--exclude-pids", i + 1 < args.count {
                for part in args[i + 1].split(separator: ",") {
                    if let p = Int32(part.trimmingCharacters(in: .whitespaces)), p > 0 {
                        excludePids.insert(p)
                    }
                }
                i += 1
            }
            i += 1
        }

        if #available(macOS 14.0, *) {
            let helper = SCKHelper(maxEdge: maxEdge, jpegQuality: quality, fps: fps, excludePids: excludePids)
            do {
                if mode == "once" {
                    try await helper.captureOnce()
                } else {
                    try await helper.runStream()
                }
            } catch {
                fputs("SCK_ERROR: \(error.localizedDescription)\n", stderr)
                exit(1)
            }
        } else {
            fputs("SCK_ERROR: macOS 14.0+ required\n", stderr)
            exit(3)
        }
    }
}
