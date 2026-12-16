import Darwin
import Foundation
import SwiftUI
import UIKit
import os

// Mac Catalyst provider layout patch for FaceTime / MacInCallService
// (`com.apple.InCallService`).
//
// In FaceTimeMac.ActivityExpandedView.body, Apple constrains the expanded call card
// (CallNotificationView, NoticeNotificationView, NoticeView, DialPromptView) to
// CallNotificationView.Constants.width (285pt):
//   - Branch 0 (override / compact): ._FlexFrameLayout(maxWidth: 285).fixedSize(horizontal: true, vertical: false)
//   - Branch 1 (standard expanded):  ._FrameLayout(width: 285)
//
// Inside CallNotificationView, CommunicationsUI.AvoidsObstruction shifts only the
// title/subtitle VStack below the 38pt physical notch, assuming the 44x44pt contact
// avatar sits in the left wing and trailing controls (info button or incoming-call
// Decline/Accept buttons) sit in the right wing. Because MenuBarAgent's 384pt platter
// centers the 285pt card, the avatar and trailing controls collide with the 220pt
// MacBook camera notch while leaving ~50pt dead black wings on each side.
//
// Widening ActivityExpandedView to notchWidth + 216pt (436pt on a 220pt notch ->
// 108pt per wing) places the avatar cleanly in the left wing, clears both single
// trailing controls ((i)) and dual incoming-call buttons (Decline + Accept, 100pt)
// in the right wing, and spreads HUDControlsView's 5 bottom buttons evenly across
// the platter with zero dead black wings—while preserving Apple's native 285pt width
// on external non-notched displays.

private let faceTimeExpandedMangle = "11FaceTimeMac20ActivityExpandedViewV"
private let faceTimeExecutable =
  "/System/Library/CoreServices/MacInCallService.app/Contents/MacOS/MacInCallService"
// 2 * (16pt outer padding + 38pt Decline + 8pt gap + 38pt Accept + 8pt notch clearance) = 216pt
// -> 436pt on a 220pt notch (108pt per wing).
let faceTimeExpandedWingSpan: CGFloat = 216

private let faceTimeReadiness = OSAllocatedUnfairLock<Int32>(initialState: 0)

@_silgen_name("mi_is_supported_build") private func rightBuild() -> Bool
@_silgen_name("mi_is_writable_region") private func rawIsWritableRegion(
  _ address: UnsafeRawPointer, _ bytes: Int
) -> Bool
@_silgen_name("mi_type_layout_size") private func typeLayoutSize(_ type: Any.Type) -> Int
@_silgen_name("mi_prepare_witness_body") private func prepareWitnessBody(
  _ index: UInt32, _ slot: UnsafeMutablePointer<UInt>, _ discriminator: UInt32
) -> UInt

@_silgen_name("swift_reflectionMirror_recursiveCount") private func fieldCount(_ type: Any.Type)
  -> Int
@_silgen_name("swift_reflectionMirror_recursiveChildMetadata") private func fieldType(
  _ t: Any.Type, _ i: Int, _ d: UnsafeMutableRawPointer
) -> Any.Type
@_silgen_name("swift_reflectionMirror_recursiveChildOffset") private func fieldOffset(
  _ t: Any.Type, _ i: Int
) -> Int

private struct ReflectionFieldMetadata {
  var name: UnsafePointer<CChar>? = nil
  var freeName: (@convention(c) (UnsafePointer<CChar>?) -> Void)? = nil
  var isStrong: Bool = false
  var isVar: Bool = false
}

private func fieldInfo(_ type: Any.Type, _ name: String) -> (Int, Any.Type)? {
  for index in 0..<fieldCount(type) {
    var metadata = ReflectionFieldMetadata()
    let field = withUnsafeMutablePointer(to: &metadata) { fieldType(type, index, $0) }
    let matches = metadata.name.map { String(cString: $0) == name } ?? false
    if let free = metadata.freeName { free(metadata.name) }
    if matches { return (fieldOffset(type, index), field) }
  }
  return nil
}

private func genericTypeArguments(_ type: Any.Type, count: Int) -> [Any.Type] {
  let metadata = unsafeBitCast(type, to: UnsafeRawPointer.self)
  return (0..<count).map { index in
    let arg = metadata.advanced(by: 16 + index * MemoryLayout<UnsafeRawPointer>.size)
      .load(as: UnsafeRawPointer.self)
    return unsafeBitCast(arg, to: Any.Type.self)
  }
}

private func witnessTable(_ t: any View.Type) -> UnsafeMutablePointer<UInt> {
  var t = t
  return withUnsafeBytes(of: &t) {
    $0.load(
      fromByteOffset: MemoryLayout<UnsafeRawPointer>.size, as: UnsafeMutablePointer<UInt>.self)
  }
}

private func isWritableRegion(_ p: UnsafeMutablePointer<UInt>, bytes: Int) -> Bool {
  rawIsWritableRegion(UnsafeRawPointer(p), bytes)
}

struct FaceTimeNotchMetrics: Equatable {
  let width: CGFloat
  let height: CGFloat
  let centeredDisplayWidth: CGFloat
}

private struct FaceTimeExpandedPatchPlan {
  let condTagOffset: Int
  let flexMinWidthOffset: Int
  let flexIdealWidthOffset: Int
  let flexMaxWidthOffset: Int
  let frameWidthOffset: Int
}

private nonisolated(unsafe) var faceTimePlan: FaceTimeExpandedPatchPlan?
private nonisolated(unsafe) var faceTimeInstalledSlots: [(UnsafeMutablePointer<UInt>, UInt, UInt)] =
  []
private nonisolated(unsafe) var faceTimeHandler:
  ((UnsafeRawPointer, UnsafeMutableRawPointer) -> Void)?

private func screenNotchMetrics(_ screen: NSObject) -> FaceTimeNotchMetrics? {
  let safeSel = NSSelectorFromString("safeAreaInsets")
  let leftSel = NSSelectorFromString("auxiliaryTopLeftArea")
  let rightSel = NSSelectorFromString("auxiliaryTopRightArea")
  let frameSel = NSSelectorFromString("frame")
  guard screen.responds(to: safeSel),
    screen.responds(to: leftSel),
    screen.responds(to: rightSel),
    screen.responds(to: frameSel)
  else { return nil }

  typealias InsetsFn = @convention(c) (AnyObject, Selector) -> UIEdgeInsets
  typealias RectFn = @convention(c) (AnyObject, Selector) -> CGRect
  let getInsets = unsafeBitCast(screen.method(for: safeSel), to: InsetsFn.self)
  let getLeft = unsafeBitCast(screen.method(for: leftSel), to: RectFn.self)
  let getRight = unsafeBitCast(screen.method(for: rightSel), to: RectFn.self)
  let getFrame = unsafeBitCast(screen.method(for: frameSel), to: RectFn.self)

  let insets = getInsets(screen, safeSel)
  guard insets.top > 0 else { return nil }
  let left = getLeft(screen, leftSel)
  let right = getRight(screen, rightSel)
  let frame = getFrame(screen, frameSel)
  guard left.width > 0, right.width > 0 else { return nil }
  let notchWidth = right.minX - left.maxX
  guard notchWidth > 0 else { return nil }
  let mid = (left.maxX + right.minX) * 0.5
  let centeredWidth = 2 * min(mid - frame.minX, frame.maxX - mid)
  guard centeredWidth > 0 else { return nil }
  return FaceTimeNotchMetrics(
    width: notchWidth, height: insets.top, centeredDisplayWidth: centeredWidth)
}

private func physicalNotchScreens() -> [FaceTimeNotchMetrics] {
  guard let cls = NSClassFromString("NSScreen") as? NSObject.Type else { return [] }
  let screensSel = NSSelectorFromString("screens")
  guard cls.responds(to: screensSel),
    let screens = cls.perform(screensSel)?.takeUnretainedValue() as? [NSObject]
  else { return [] }
  return screens.compactMap(screenNotchMetrics)
}

private func mainScreenNotchMetrics() -> FaceTimeNotchMetrics? {
  guard let cls = NSClassFromString("NSScreen") as? NSObject.Type else { return nil }
  let mainSel = NSSelectorFromString("mainScreen")
  if cls.responds(to: mainSel),
    let main = cls.perform(mainSel)?.takeUnretainedValue() as? NSObject
  {
    return screenNotchMetrics(main)
  }
  let screensSel = NSSelectorFromString("screens")
  if cls.responds(to: screensSel),
    let first = (cls.perform(screensSel)?.takeUnretainedValue() as? [NSObject])?.first
  {
    return screenNotchMetrics(first)
  }
  return nil
}

func matchFaceTimeNotch(
  obstructionSize: CGSize, screens: [FaceTimeNotchMetrics]
) -> FaceTimeNotchMetrics? {
  guard obstructionSize.width.isFinite, obstructionSize.height.isFinite,
    obstructionSize.width > 0, obstructionSize.height > 0
  else { return nil }
  for screen in screens {
    guard screen.width > 0, screen.height > 0 else { continue }
    if abs(screen.width - obstructionSize.width) <= 4
      && abs(screen.height - obstructionSize.height) <= 4
    {
      return screen
    }
  }
  return nil
}

func faceTimeTargetWidth(notchWidth: CGFloat, centeredDisplayWidth: CGFloat) -> CGFloat {
  min(notchWidth + faceTimeExpandedWingSpan, centeredDisplayWidth)
}

private enum SceneObstructionState {
  case obstructed(CGSize)
  case detached
  case unknown
}

private func isDetachedObstructionLocation(_ raw: Any?) -> Bool {
  guard let raw else { return false }
  if let data = raw as? Data {
    if let json = try? JSONSerialization.jsonObject(with: data, options: .fragmentsAllowed) {
      if let dict = json as? [String: Any] { return dict["noObstruction"] != nil }
      if let str = json as? String { return str == "noObstruction" }
    }
    if let text = String(data: data, encoding: .utf8) {
      return text.contains("noObstruction")
    }
    return false
  }
  if let dict = raw as? [String: Any] { return dict["noObstruction"] != nil }
  if let str = raw as? String { return str == "noObstruction" }
  return false
}

private func expandedSceneObstructionState() -> SceneObstructionState {
  guard Thread.isMainThread else { return .unknown }
  let scenes = UIApplication.shared.connectedScenes.compactMap { $0 as? UIWindowScene }
    .filter { $0.session.role.rawValue == "integratedExpanded" }
  guard !scenes.isEmpty else { return .unknown }

  func priority(_ state: UIScene.ActivationState) -> Int {
    switch state {
    case .foregroundActive: return 0
    case .foregroundInactive: return 1
    case .background: return 2
    case .unattached: return 3
    @unknown default: return 4
    }
  }

  let fbsSel = NSSelectorFromString("_FBSScene")
  let settingsSel = NSSelectorFromString("settings")
  let rectSel = NSSelectorFromString("integratedObstructionRect")
  let locSel = NSSelectorFromString("integratedObstructionLocation")

  var sawDetached = false
  for scene in scenes.sorted(by: { priority($0.activationState) < priority($1.activationState) }) {
    guard scene.responds(to: fbsSel),
      let fbs = scene.perform(fbsSel)?.takeUnretainedValue() as? NSObject,
      fbs.responds(to: settingsSel),
      let settings = fbs.perform(settingsSel)?.takeUnretainedValue() as? NSObject
    else { continue }

    if settings.responds(to: locSel),
      let loc = settings.perform(locSel)?.takeUnretainedValue(),
      isDetachedObstructionLocation(loc)
    {
      sawDetached = true
      continue
    }

    if settings.responds(to: rectSel),
      let rawRect = settings.perform(rectSel)?.takeUnretainedValue() as? NSValue
    {
      let rect = rawRect.cgRectValue
      if rect.width.isFinite, rect.height.isFinite, rect.width > 0, rect.height > 0 {
        return .obstructed(rect.size)
      }
    }
  }
  return sawDetached ? .detached : .unknown
}

private func activeFaceTimeNotch() -> FaceTimeNotchMetrics? {
  switch expandedSceneObstructionState() {
  case .detached:
    return nil
  case .obstructed(let obsSize):
    return matchFaceTimeNotch(obstructionSize: obsSize, screens: physicalNotchScreens())
  case .unknown:
    return mainScreenNotchMetrics()
  }
}

private func resolveFaceTimeExpandedPlan(
  _ bodyType: Any.Type, totalSize: Int
) -> FaceTimeExpandedPatchPlan? {
  var current = bodyType
  var baseOffset = 0
  while String(reflecting: current).hasPrefix("SwiftUI.ModifiedContent<") {
    guard let contentField = fieldInfo(current, "content") else { return nil }
    baseOffset += contentField.0
    current = contentField.1
  }
  guard String(reflecting: current).hasPrefix("SwiftUI._ConditionalContent<") else { return nil }

  let branches = genericTypeArguments(current, count: 2)
  let condSize = typeLayoutSize(current)
  let payloadSize = max(typeLayoutSize(branches[0]), typeLayoutSize(branches[1]))
  let condTagOffset = baseOffset + payloadSize
  guard condSize == payloadSize + 1, condTagOffset >= 0, condTagOffset + 1 <= totalSize else {
    return nil
  }

  // Branch 0: ModifiedContent<ModifiedContent<..., SwiftUI._FlexFrameLayout>, SwiftUI._FixedSizeLayout>
  let b0 = branches[0]
  guard String(reflecting: b0).hasPrefix("SwiftUI.ModifiedContent<"),
    let b0FixedMod = fieldInfo(b0, "modifier"),
    String(reflecting: b0FixedMod.1) == "SwiftUI._FixedSizeLayout",
    let b0Inner = fieldInfo(b0, "content"),
    String(reflecting: b0Inner.1).hasPrefix("SwiftUI.ModifiedContent<"),
    let b0FlexMod = fieldInfo(b0Inner.1, "modifier"),
    String(reflecting: b0FlexMod.1) == "SwiftUI._FlexFrameLayout",
    let minW = fieldInfo(b0FlexMod.1, "minWidth"), minW.1 == CGFloat?.self,
    let idealW = fieldInfo(b0FlexMod.1, "idealWidth"), idealW.1 == CGFloat?.self,
    let maxW = fieldInfo(b0FlexMod.1, "maxWidth"), maxW.1 == CGFloat?.self
  else { return nil }

  let flexBase = baseOffset + b0Inner.0 + b0FlexMod.0
  let flexMinOff = flexBase + minW.0
  let flexIdealOff = flexBase + idealW.0
  let flexMaxOff = flexBase + maxW.0

  // Branch 1: ModifiedContent<..., SwiftUI._FrameLayout>
  let b1 = branches[1]
  guard String(reflecting: b1).hasPrefix("SwiftUI.ModifiedContent<"),
    let b1FrameMod = fieldInfo(b1, "modifier"),
    String(reflecting: b1FrameMod.1) == "SwiftUI._FrameLayout",
    let widthField = fieldInfo(b1FrameMod.1, "width"), widthField.1 == CGFloat?.self
  else { return nil }

  let frameWidthOff = baseOffset + b1FrameMod.0 + widthField.0

  let optSize = MemoryLayout<CGFloat?>.size
  let optAlign = MemoryLayout<CGFloat?>.alignment
  for off in [flexMinOff, flexIdealOff, flexMaxOff, frameWidthOff] {
    guard off >= 0, off % optAlign == 0, off + optSize <= totalSize else { return nil }
  }

  return FaceTimeExpandedPatchPlan(
    condTagOffset: condTagOffset,
    flexMinWidthOffset: flexMinOff,
    flexIdealWidthOffset: flexIdealOff,
    flexMaxWidthOffset: flexMaxOff,
    frameWidthOffset: frameWidthOff
  )
}

@discardableResult
private func applyFaceTimeExpandedWidthInMemory(
  _ out: UnsafeMutableRawPointer,
  plan: FaceTimeExpandedPatchPlan,
  targetWidth: CGFloat?
) -> CGFloat? {
  guard let target = targetWidth, target.isFinite, target > 0 else { return nil }
  let tag = out.load(fromByteOffset: plan.condTagOffset, as: UInt8.self)
  if tag == 0 {
    let maxPtr = out.advanced(by: plan.flexMaxWidthOffset).assumingMemoryBound(to: CGFloat?.self)
    guard let current = maxPtr.pointee, current.isFinite, current >= 200, current < target else {
      return nil
    }
    let minPtr = out.advanced(by: plan.flexMinWidthOffset).assumingMemoryBound(to: CGFloat?.self)
    let idealPtr = out.advanced(by: plan.flexIdealWidthOffset).assumingMemoryBound(to: CGFloat?.self)
    minPtr.pointee = target
    idealPtr.pointee = target
    maxPtr.pointee = target
    return target
  }
  if tag == 1 {
    let widthPtr = out.advanced(by: plan.frameWidthOffset).assumingMemoryBound(to: CGFloat?.self)
    guard let current = widthPtr.pointee, current.isFinite, current >= 200, current < target else {
      return nil
    }
    widthPtr.pointee = target
    return target
  }
  return nil
}

private func prepareFaceTimeHooks<V: View>(_ expandedType: V.Type) -> Int32 {
  if !faceTimeInstalledSlots.isEmpty { return 1 }
  guard
    let plan = resolveFaceTimeExpandedPlan(V.Body.self, totalSize: MemoryLayout<V.Body>.size),
    let req = dlsym(UnsafeMutableRawPointer(bitPattern: -2), "$s7SwiftUI4ViewP4body4BodyQzvgTq")
  else { return -3 }

  let slot = witnessTable(expandedType) + 6
  guard isWritableRegion(slot, bytes: MemoryLayout<UInt>.size) else { return -4 }

  let discriminator = req.load(as: UInt32.self) >> 16
  let replacement = prepareWitnessBody(0, slot, discriminator)
  guard replacement != 0 else { return -5 }

  faceTimePlan = plan
  faceTimeHandler = { _, out in
    guard let plan = faceTimePlan, let notch = activeFaceTimeNotch() else { return }
    let target = faceTimeTargetWidth(
      notchWidth: notch.width, centeredDisplayWidth: notch.centeredDisplayWidth)
    applyFaceTimeExpandedWidthInMemory(out, plan: plan, targetWidth: target)
  }

  faceTimeInstalledSlots = [(slot, slot.pointee, replacement)]
  slot.pointee = replacement
  return 1
}

func installFaceTimePatches() -> Int32 {
  guard let expanded = _typeByName(faceTimeExpandedMangle) as? any View.Type else { return -2 }
  func open<V: View>(_ t: V.Type) -> Int32 { prepareFaceTimeHooks(t) }
  return open(expanded)
}

@_cdecl("mi_facetime_enable") public func enableFaceTime() -> Int32 {
  guard rightBuild(), Bundle.main.executablePath == faceTimeExecutable else { return -1 }
  DispatchQueue.main.async {
    let result = installFaceTimePatches()
    faceTimeReadiness.withLock { $0 = result }
  }
  return 0
}

@_cdecl("mi_facetime_status") public func faceTimeStatus() -> Int32 {
  faceTimeReadiness.withLock { $0 }
}

@_cdecl("mi_facetime_body_result") public func adjustFaceTimeBody(
  _ native: UnsafeRawPointer, _ out: UnsafeMutableRawPointer
) {
  faceTimeHandler?(native, out)
}

#if MACISLAND_TESTING
@_cdecl("mi_facetime_self_test") public func runFaceTimeSelfTest() -> Int32 {
  let first = installFaceTimePatches()
  let second = installFaceTimePatches()
  guard first == 1, second == 1 else { return -1 }

  let macBook = [FaceTimeNotchMetrics(width: 220, height: 38, centeredDisplayWidth: 1800)]
  guard
    matchFaceTimeNotch(obstructionSize: CGSize(width: 222, height: 40), screens: macBook)
      == macBook[0],
    matchFaceTimeNotch(obstructionSize: CGSize(width: 59, height: 32), screens: macBook) == nil,
    matchFaceTimeNotch(obstructionSize: CGSize(width: 126, height: 37), screens: macBook) == nil,
    matchFaceTimeNotch(obstructionSize: .zero, screens: macBook) == nil,
    faceTimeTargetWidth(notchWidth: 220, centeredDisplayWidth: 1800) == 436,
    faceTimeTargetWidth(notchWidth: 220, centeredDisplayWidth: 400) == 400,
    isDetachedObstructionLocation("{\"noObstruction\":{}}".data(using: .utf8)),
    !isDetachedObstructionLocation("{\"midXMinY\":{}}".data(using: .utf8))
  else { return -10 }

  @ViewBuilder func sampleExpandedBranch(compact: Bool, width: CGFloat) -> some View {
    if compact {
      Group { Text("Call") }
        .frame(maxWidth: width)
        .fixedSize(horizontal: true, vertical: false)
    } else {
      Group { Text("Call") }
        .frame(width: width)
    }
  }
  func sampleExpandedView(compact: Bool, width: CGFloat) -> some View {
    sampleExpandedBranch(compact: compact, width: width)
      .preferredColorScheme(.dark)
  }

  func verifyBranch<V: View>(
    _ view: V,
    targetWidth: CGFloat?,
    expectedApplied: CGFloat?,
    verify: (UnsafeMutableRawPointer, FaceTimeExpandedPatchPlan) -> Bool
  ) -> Bool {
    guard let plan = resolveFaceTimeExpandedPlan(V.self, totalSize: MemoryLayout<V>.size) else {
      return false
    }
    var box = view
    return withUnsafeMutablePointer(to: &box) { ptr -> Bool in
      let raw = UnsafeMutableRawPointer(ptr)
      let applied = applyFaceTimeExpandedWidthInMemory(raw, plan: plan, targetWidth: targetWidth)
      guard applied == expectedApplied else { return false }
      return verify(raw, plan)
    }
  }

  // Branch 0 (compact): _FlexFrameLayout(maxWidth: 285).fixedSize(horizontal: true, vertical: false)
  guard
    verifyBranch(
      sampleExpandedView(compact: true, width: 285),
      targetWidth: 436,
      expectedApplied: 436,
      verify: { raw, plan in
        raw.load(fromByteOffset: plan.condTagOffset, as: UInt8.self) == 0
          && raw.advanced(by: plan.flexMinWidthOffset).assumingMemoryBound(to: CGFloat?.self).pointee
            == 436
          && raw.advanced(by: plan.flexIdealWidthOffset).assumingMemoryBound(to: CGFloat?.self).pointee
            == 436
          && raw.advanced(by: plan.flexMaxWidthOffset).assumingMemoryBound(to: CGFloat?.self).pointee
            == 436
      }
    ),
    // Branch 1 (standard expanded): _FrameLayout(width: 285) -> 436
    verifyBranch(
      sampleExpandedView(compact: false, width: 285),
      targetWidth: 436,
      expectedApplied: 436,
      verify: { raw, plan in
        raw.load(fromByteOffset: plan.condTagOffset, as: UInt8.self) == 1
          && raw.advanced(by: plan.frameWidthOffset).assumingMemoryBound(to: CGFloat?.self).pointee
            == 436
      }
    ),
    // External display (targetWidth == nil) keeps stock 285pt on both branches.
    verifyBranch(
      sampleExpandedView(compact: false, width: 285),
      targetWidth: nil,
      expectedApplied: nil,
      verify: { raw, plan in
        raw.advanced(by: plan.frameWidthOffset).assumingMemoryBound(to: CGFloat?.self).pointee == 285
      }
    ),
    verifyBranch(
      sampleExpandedView(compact: true, width: 285),
      targetWidth: nil,
      expectedApplied: nil,
      verify: { raw, plan in
        raw.advanced(by: plan.flexMaxWidthOffset).assumingMemoryBound(to: CGFloat?.self).pointee == 285
          && raw.advanced(by: plan.flexMinWidthOffset).assumingMemoryBound(to: CGFloat?.self).pointee
            == nil
      }
    ),
    // Already wider than target (500pt) -> untouched.
    verifyBranch(
      sampleExpandedView(compact: false, width: 500),
      targetWidth: 436,
      expectedApplied: nil,
      verify: { raw, plan in
        raw.advanced(by: plan.frameWidthOffset).assumingMemoryBound(to: CGFloat?.self).pointee == 500
      }
    ),
    // Narrow non-card width (< 200pt) -> untouched.
    verifyBranch(
      sampleExpandedView(compact: false, width: 120),
      targetWidth: 436,
      expectedApplied: nil,
      verify: { raw, plan in
        raw.advanced(by: plan.frameWidthOffset).assumingMemoryBound(to: CGFloat?.self).pointee == 120
      }
    )
  else { return -11 }

  return 1
}
#endif
