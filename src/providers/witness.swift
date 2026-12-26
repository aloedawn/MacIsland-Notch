import AppKit
import Darwin
import SwiftUI

enum ProviderConstants {
  // Space between a wing item (e.g. artwork / trailing accessory) and the camera housing.
  static let notchClearance: CGFloat = 12
  static let defaultExpandedArtworkWidth: CGFloat = 52
}

@_silgen_name("mi_call_metadata_accessor") func callMetadataAccessor(
  _ rawFunction: UnsafeRawPointer, _ request: UInt
) -> UnsafeRawPointer

@_silgen_name("mi_get_generic_metadata") func getGenericTypeMetadata(
  _ request: UInt, _ arguments: UnsafeRawPointer, _ descriptor: UnsafeRawPointer
) -> UnsafeRawPointer

@_silgen_name("mi_is_optional_some") private func rawIsOptionalSome(
  _ enumAddr: UnsafeRawPointer, _ wrappedMetadata: UnsafeRawPointer
) -> Bool

func isOptionalSome(_ enumAddr: UnsafeRawPointer, _ wrappedType: Any.Type) -> Bool {
  rawIsOptionalSome(enumAddr, unsafeBitCast(wrappedType, to: UnsafeRawPointer.self))
}

func child(_ value: Any, _ name: String) -> Any? {
  Mirror(reflecting: value).children.first(where: { $0.label == name })?.value
}

func valueName(_ value: Any) -> String {
  String(reflecting: type(of: value))
}

func anyView(_ value: Any) -> AnyView? {
  guard let v = value as? any View else { return nil }
  return AnyView(v)
}

func stackChildren(_ value: Any) -> [Any]? {
  guard let tree = child(value, "_tree"), let tupleView = child(tree, "content"),
    let tuple = child(tupleView, "content")
  else { return nil }
  let fields = Mirror(reflecting: tuple)
  guard fields.displayStyle == .tuple else { return nil }
  return fields.children.map(\.value)
}

func screenNotch(_ screen: NSScreen) -> ScreenNotch? {
  guard let left = screen.auxiliaryTopLeftArea, let right = screen.auxiliaryTopRightArea
  else { return nil }
  return ScreenNotch.geometry(
    frame: screen.frame, left: left, right: right, height: screen.safeAreaInsets.top)
}

func cutoutScreen(_ size: CGSize) -> NSScreen? {
  NSScreen.screens.first { screen in
    guard let notch = screenNotch(screen) else { return false }
    return ScreenNotch.matches(notch.size, obstruction: size)
  }
}

@_silgen_name("move_signed") func signedEntry(
  _ source: UnsafeMutablePointer<UInt>, _ destination: UnsafeMutablePointer<UInt>,
  _ discriminator: UInt32
) -> UInt

func nestedFieldOffset<Root, Value>(
  _ root: Root.Type, _ names: [String], _ expected: Value.Type
) -> Int? {
  var type: Any.Type = root
  var offset = 0
  for name in names {
    guard let (childOffset, childType) = fieldInfo(type, name) else { return nil }
    offset += childOffset
    type = childType
  }
  guard type == expected, offset >= 0, offset % MemoryLayout<Value>.alignment == 0,
    offset + MemoryLayout<Value>.size <= MemoryLayout<Root>.size
  else { return nil }
  return offset
}
