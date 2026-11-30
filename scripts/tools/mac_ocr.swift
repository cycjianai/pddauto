import Foundation
import Vision
import AppKit

func recognizeFile(_ path: String) -> [String: Any] {
    guard let nsImg = NSImage(contentsOfFile: path),
          let cgImg = nsImg.cgImage(forProposedRect: nil, context: nil, hints: nil) else {
        return ["error": "Failed to load image: \(path)", "observations": []]
    }
    var results: [[String: Any]] = []
    let req = VNRecognizeTextRequest { request, error in
        guard error == nil, let obs = request.results as? [VNRecognizedTextObservation] else { return }
        for o in obs {
            guard let top = o.topCandidates(1).first else { continue }
            let b = o.boundingBox
            results.append([
                "text": top.string,
                "x": Double(b.origin.x),
                "y": Double(b.origin.y),
                "width": Double(b.size.width),
                "height": Double(b.size.height),
            ])
        }
    }
    req.recognitionLanguages = ["zh-Hans", "en-US"]
    req.recognitionLevel = .accurate
    req.usesLanguageCorrection = true

    do {
        let handler = VNImageRequestHandler(cgImage: cgImg, options: [:])
        try handler.perform([req])
    } catch {
        return ["error": "Vision perform failed: \(error.localizedDescription)", "observations": []]
    }
    return ["observations": results]
}

func emitJSON(_ payload: [String: Any]) {
    if let jsonData = try? JSONSerialization.data(withJSONObject: payload, options: []),
       let s = String(data: jsonData, encoding: .utf8) {
        print(s)
        fflush(stdout)
    } else {
        print("{\"error\":\"json_encode_failed\",\"observations\":[]}")
        fflush(stdout)
    }
}

guard CommandLine.arguments.count >= 2 else {
    fputs("Usage: mac_ocr <image_path> | mac_ocr --daemon\n", stderr)
    exit(1)
}

if CommandLine.arguments[1] == "--daemon" {
    while let rawLine = readLine(strippingNewline: true) {
        let path = rawLine.trimmingCharacters(in: .whitespacesAndNewlines)
        if path.isEmpty || path == "__QUIT__" {
            break
        }
        autoreleasepool {
            emitJSON(recognizeFile(path))
        }
    }
    exit(0)
}

let path = CommandLine.arguments[1]
let payload = recognizeFile(path)
if let err = payload["error"] as? String {
    fputs("\(err)\n", stderr)
    exit(2)
}
emitJSON(payload)
