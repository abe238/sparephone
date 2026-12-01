// swift-tools-version:5.9
import PackageDescription
// FluidAudio is pinned to exactly the version the speech bench measured (0.17.7); Package.resolved pins its revision.
let package = Package(
    name: "ultra-stt",
    platforms: [.macOS("26.0")],
    dependencies: [.package(url: "https://github.com/FluidInference/FluidAudio.git", exact: "0.17.7")],
    targets: [.executableTarget(name: "ultra-stt", dependencies: [.product(name: "FluidAudio", package: "FluidAudio")], path: "Sources/ultra-stt")]
)
