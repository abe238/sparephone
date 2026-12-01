// ultra-stt: a long-lived speech-to-text helper for the voice agent (Parakeet Ultra through FluidAudio, Core ML).
// Usage: ultra-stt --model <folder of the Parakeet Ultra model>
//
// Protocol (version 1), all on stdin and stdout, nothing else is ever printed there:
//   1. After the model is loaded and warmed up: one JSON line  {"ready":true,"proto":1,"load_s":<seconds>}
//      A failure to start prints one line  {"error":"<code>"}  and exits 2. Codes are fixed words, never paths or text.
//   2. Then, per utterance, the caller sends a 4 byte little-endian byte count N followed by N bytes of 16 kHz mono
//      signed 16-bit little-endian PCM. The helper answers with exactly one JSON line:
//      {"text":"..."}  (an empty string means the recognizer heard nothing)  or  {"error":"<code>"}.
//   3. When stdin closes the helper exits 0, so it can never outlive the agent that started it.
// The model is loaded from the local folder only (ModelHub.offlineMode): nothing is ever downloaded here. Transcribed
// text goes to stdout in the reply and nowhere else: stderr and logs never carry it.
// The recognizer settings are the ones the bench measured (bench main.swift): English, encoder on the Neural Engine.
import Foundation
import CoreML
import FluidAudio

func reply(_ obj: [String: Any]) {
    guard let data = try? JSONSerialization.data(withJSONObject: obj, options: [.withoutEscapingSlashes]) else { exit(5) }
    var out = data
    out.append(10)
    FileHandle.standardOutput.write(out)
}

func fail(_ code: String, exitCode: Int32 = 2) -> Never {
    reply(["error": code])
    exit(exitCode)
}

/// Exactly `n` bytes from stdin; nil when stdin closed before the first byte (a clean end), exit 3 when it closed mid-block.
func readExact(_ n: Int) -> Data? {
    var buf = Data()
    while buf.count < n {
        let chunk = FileHandle.standardInput.readData(ofLength: n - buf.count)
        if chunk.isEmpty {
            if buf.isEmpty { return nil }
            exit(3)
        }
        buf.append(chunk)
    }
    return buf
}

let args = CommandLine.arguments
guard args.count == 3, args[1] == "--model" else { fail("usage") }
let dir = URL(fileURLWithPath: args[2])
var isDir: ObjCBool = false
guard FileManager.default.fileExists(atPath: dir.path, isDirectory: &isDir), isDir.boolValue else { fail("model_missing") }

ModelHub.offlineMode = true
// Each repo is pinned to the commit its model files were taken from; FluidAudio treats a folder whose
// .fluidaudio-revision marker differs from the requested revision as stale. Same pin as the bench.
ModelRegistry.revisionOverrides.merge([
    "FluidInference/parakeet-ultra-coreml": "95eaa59a39d4394f047a4dc5cce480388a60d1b6"]) { _, pin in pin }

let t0 = ProcessInfo.processInfo.systemUptime
let mgr = AsrManager(config: .default)
do {
    let models = try await AsrModels.load(from: dir, version: .ultra, encoderComputeUnits: .cpuAndNeuralEngine)
    try await mgr.loadModels(models)
} catch {
    fail("model_load_failed")
}

func run(_ x: [Float]) async throws -> String {
    var state = TdtDecoderState.make(decoderLayers: await mgr.decoderLayerCount)
    let r = try await mgr.transcribe(x, decoderState: &state, language: Language(rawValue: "en"))
    return r.text.trimmingCharacters(in: .whitespacesAndNewlines)
}

do { _ = try await run([Float](repeating: 0, count: 16000)) } catch { fail("warmup_failed") }
reply(["ready": true, "proto": 1, "load_s": ProcessInfo.processInfo.systemUptime - t0])

let maxBytes = 64 * 1024 * 1024
while let head = readExact(4) {
    let n = Int(head[0]) | Int(head[1]) << 8 | Int(head[2]) << 16 | Int(head[3]) << 24
    if n > maxBytes { fail("too_long", exitCode: 4) }          // the stream cannot be resynchronized: end it
    let pcm = n == 0 ? Data() : (readExact(n) ?? Data())
    if n > 0 && pcm.isEmpty { exit(3) }
    var x = [Float](repeating: 0, count: pcm.count / 2)
    pcm.withUnsafeBytes { raw in
        for k in 0..<x.count {
            let lo = raw[2 * k], hi = raw[2 * k + 1]
            x[k] = Float(Int16(bitPattern: UInt16(lo) | UInt16(hi) << 8)) / 32768.0
        }
    }
    if x.isEmpty { reply(["text": ""]); continue }
    // FluidAudio refuses audio under about a quarter second (measured: 1600 samples fail, 8000 pass). Pad a short utterance
    // with silence up to one second (the warm-up size) so a quick "no" is transcribed, not an error. Longer audio is untouched.
    if x.count < 16000 { x += [Float](repeating: 0, count: 16000 - x.count) }
    do { reply(["text": try await run(x)]) } catch { reply(["error": "transcribe_failed"]) }
}
exit(0)
