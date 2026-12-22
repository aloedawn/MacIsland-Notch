import Darwin
import SwiftUI

// Runtime reflection and witness patching shared by the macOS provider library
// and the Mac Catalyst call library. Keep AppKit and UIKit out of this file.

@_silgen_name("mi_is_supported_build") func rightBuild() -> Bool

@_silgen_name("mi_is_writable_region") private func rawIsWritableRegion(
  _ address: UnsafeRawPointer, _ bytes: Int
) -> Bool

@_silgen_name("mi_type_layout_size") func typeLayoutSize(_ type: Any.Type) -> Int

@_silgen_name("mi_prepare_witness_body") func prepareWitnessBody(
  _ index: UInt32, _ slot: UnsafeMutablePointer<UInt>, _ discriminator: UInt32
) -> UInt

func witnessTable(_ t: any View.Type) -> UnsafeMutablePointer<UInt> {
  var t = t
  return withUnsafeBytes(of: &t) {
    $0.load(
      fromByteOffset: MemoryLayout<UnsafeRawPointer>.size, as: UnsafeMutablePointer<UInt>.self)
  }
}

func isWritableRegion(_ p: UnsafeMutablePointer<UInt>, bytes: Int) -> Bool {
  rawIsWritableRegion(UnsafeRawPointer(p), bytes)
}

func genericTypeArguments(_ type: Any.Type, count: Int) -> [Any.Type] {
  let metadata = unsafeBitCast(type, to: UnsafeRawPointer.self)
  return (0..<count).map { index in
    let arg = metadata.advanced(by: 16 + index * MemoryLayout<UnsafeRawPointer>.size)
      .load(as: UnsafeRawPointer.self)
    return unsafeBitCast(arg, to: Any.Type.self)
  }
}

@_silgen_name("swift_reflectionMirror_recursiveCount") private func fieldCount(_ type: Any.Type)
  -> Int
@_silgen_name("swift_reflectionMirror_recursiveChildMetadata") private func fieldType(
  _ t: Any.Type, _ i: Int, _ d: UnsafeMutableRawPointer
) -> Any.Type
@_silgen_name("swift_reflectionMirror_recursiveChildOffset") private func fieldOffset(
  _ t: Any.Type, _ i: Int
) -> Int

// _FieldReflectionMetadata from the Swift runtime's ReflectionMirror interface.
private struct ReflectionFieldMetadata {
  var name: UnsafePointer<CChar>? = nil
  var freeName: (@convention(c) (UnsafePointer<CChar>?) -> Void)? = nil
  var isStrong: Bool = false
  var isVar: Bool = false
}

func fieldInfo(_ type: Any.Type, _ name: String) -> (Int, Any.Type)? {
  for index in 0..<fieldCount(type) {
    var metadata = ReflectionFieldMetadata()
    let field = withUnsafeMutablePointer(to: &metadata) { fieldType(type, index, $0) }
    let matches = metadata.name.map { String(cString: $0) == name } ?? false
    if let free = metadata.freeName { free(metadata.name) }
    if matches { return (fieldOffset(type, index), field) }
  }
  return nil
}

func resolveDynamicPath(
  _ root: Any.Type, _ names: [String], baseOffset: Int = 0
) -> (offset: Int, type: Any.Type)? {
  var current = root
  var offset = baseOffset
  for name in names {
    guard let (childOffset, childType) = fieldInfo(current, name) else { return nil }
    offset += childOffset
    current = childType
  }
  return (offset, current)
}
