import AppKit
import Darwin
import SwiftUI
import os

// Compact Wing-Split layout (416 x 152pt on a 220 x 38pt notch) for AirDropUI's
// AirDropModernReadyForOpenView ("Received N photos" card with Show in Finder / Open):
//  1. AirDropPlatter wraps AirDropModernReadyForOpenView in PlatterEnvironmentModifier
//     with a hardcoded 274pt (or 234pt) jindoLayoutMaxWidth. Widening that frame to
//     notchWidth + 196pt (98pt per wing = 16pt padding + 70pt thumbnail + 12pt notch
//     clearance) places the 34pt AirDrop icon cleanly in the left wing and the 70x70
//     preview thumbnail cleanly in the right wing, while Apple's own stacked title and
//     subtitle already begin at y = 53pt (15pt below the 38pt physical notch).
//  2. If AirDropModernReadyForOpenView takes its horizontal single-row branch (tag == 1,
//     where text sits next to the icon at y = 16pt) or if AirDropPlatter did not widen
//     (e.g. multi-monitor focus on an external display while the card renders on the
//     notched screen), fall back to lifting top padding to notchHeight + 12pt so text
//     never clips behind the camera housing.
private let airDropPlatterMangle = "9AirDropUI14AirDropPlatterV"
private let airDropReadyForOpenMangle = "9AirDropUI29AirDropModernReadyForOpenViewV"
private let airDropObstructionClearance: CGFloat = 16
// 2 * (16pt outer padding + 70pt preview thumbnail + 12pt notch clearance) = 196pt -> 416pt on 220pt notch.
let airDropCompactWingSpan: CGFloat = 196
private let airDropReadiness = OSAllocatedUnfairLock<Int32>(initialState: 0)
private let airDropLastPlatterWidth = OSAllocatedUnfairLock<CGFloat>(initialState: 0)

private struct AirDropTagCheck {
  let offset: Int
  let expected: UInt8
}

private struct AirDropPlatterPatchPlan {
  let tagChecks: [AirDropTagCheck]
  let isHostedInJindoOffset: Int
  let maxWidthOffset: Int
}

private struct AirDropReadyPatchPlan {
  let obsSizeEnvOffset: Int
  let hostedInJindoOffset: Int
  let outerTagOffset: Int
  let innerHStackTagOffset: Int
  let edgesOffset: Int
  let insetsOffset: Int
}

private nonisolated(unsafe) var airDropPlatterPlan: AirDropPlatterPatchPlan?
private nonisolated(unsafe) var airDropReadyPlan: AirDropReadyPatchPlan?
private nonisolated(unsafe) var airDropInstalledSlots: [(UnsafeMutablePointer<UInt>, UInt, UInt)] = []
private nonisolated(unsafe) var airDropPlatterHandler:
  ((UnsafeRawPointer, UnsafeMutableRawPointer) -> Void)?
private nonisolated(unsafe) var airDropReadyHandler:
  ((UnsafeRawPointer, UnsafeMutableRawPointer) -> Void)?

private func screenNotchMetrics(_ screen: NSScreen) -> (width: CGFloat, height: CGFloat, centeredDisplayWidth: CGFloat)? {
  guard screen.safeAreaInsets.top > 0,
    let left = screen.auxiliaryTopLeftArea,
    let right = screen.auxiliaryTopRightArea
  else { return nil }
  let width = right.minX - left.maxX
  guard width > 0 else { return nil }
  let mid = (left.maxX + right.minX) * 0.5
  let centeredWidth = 2 * min(mid - screen.frame.minX, screen.frame.maxX - mid)
  guard centeredWidth > 0 else { return nil }
  return (width, screen.safeAreaInsets.top, centeredWidth)
}

// Match the screen currently hosting the active menu bar / Live Activity:
// if NSScreen.main is an external non-notched display, return nil so AirDrop
// keeps Apple's native 274pt width on that external monitor.
private func activeAirDropPlatterNotch() -> (width: CGFloat, height: CGFloat, centeredDisplayWidth: CGFloat)? {
  if let main = NSScreen.main {
    return screenNotchMetrics(main)
  }
  if let first = NSScreen.screens.first {
    return screenNotchMetrics(first)
  }
  return nil
}

func matchAirDropNotch(obstructionSize: CGSize, notchSizes: [CGSize]) -> CGSize? {
  guard obstructionSize.width > 0, obstructionSize.height > 0 else { return nil }
  for notch in notchSizes {
    guard notch.width > 0, notch.height > 0 else { continue }
    guard abs(notch.width - obstructionSize.width) <= 4 else { continue }
    // Accept both canonical obstruction height (notchHeight + 2) and AirDrop's
    // clearance-extended published obstruction height (notchHeight + 2 + 16).
    if abs(notch.height - obstructionSize.height) <= 4
      || abs((notch.height + airDropObstructionClearance) - obstructionSize.height) <= 4
    {
      return notch
    }
  }
  return nil
}

private func airDropCutoutNotch(_ obstructionSize: CGSize) -> CGSize? {
  let notches = NSScreen.screens.compactMap { screen -> CGSize? in
    guard let m = screenNotchMetrics(screen) else { return nil }
    return CGSize(width: m.width, height: m.height)
  }
  return matchAirDropNotch(obstructionSize: obstructionSize, notchSizes: notches)
}

func compactAirDropTargetWidth(notchWidth: CGFloat, centeredDisplayWidth: CGFloat) -> CGFloat {
  min(notchWidth + airDropCompactWingSpan, centeredDisplayWidth)
}

private func resolveDynamicPath(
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

private func resolveAirDropPlatterPlan(
  _ type: Any.Type, baseOffset: Int, totalSize: Int, checks: [AirDropTagCheck]
) -> AirDropPlatterPatchPlan? {
  let reflected = String(reflecting: type)
  if reflected.hasPrefix("SwiftUI._ConditionalContent<") {
    let branches = genericTypeArguments(type, count: 2)
    let condSize = typeLayoutSize(type)
    let payloadSize = max(typeLayoutSize(branches[0]), typeLayoutSize(branches[1]))
    let tagOff = baseOffset + payloadSize
    guard condSize == payloadSize + 1, tagOff >= 0, tagOff + 1 <= totalSize else { return nil }
    if let found = resolveAirDropPlatterPlan(
      branches[0], baseOffset: baseOffset, totalSize: totalSize,
      checks: checks + [AirDropTagCheck(offset: tagOff, expected: 0)])
    {
      return found
    }
    return resolveAirDropPlatterPlan(
      branches[1], baseOffset: baseOffset, totalSize: totalSize,
      checks: checks + [AirDropTagCheck(offset: tagOff, expected: 1)])
  }
  guard reflected.hasPrefix("SwiftUI.ModifiedContent<"),
    let contentField = fieldInfo(type, "content"),
    String(reflecting: contentField.1) == "AirDropUI.AirDropModernReadyForOpenView",
    let modField = fieldInfo(type, "modifier"),
    String(reflecting: modField.1) == "AirDropUI.PlatterEnvironmentModifier",
    let hostedField = fieldInfo(modField.1, "isHostedInJindo"), hostedField.1 == Bool.self,
    let maxWField = fieldInfo(modField.1, "jindoLayoutMaxWidth"), maxWField.1 == CGFloat.self
  else { return nil }

  let hostedOff = baseOffset + modField.0 + hostedField.0
  let maxWOff = baseOffset + modField.0 + maxWField.0
  guard hostedOff >= 0, hostedOff + MemoryLayout<Bool>.size <= totalSize,
    maxWOff >= 0, maxWOff % MemoryLayout<CGFloat>.alignment == 0,
    maxWOff + MemoryLayout<CGFloat>.size <= totalSize
  else { return nil }

  return AirDropPlatterPatchPlan(
    tagChecks: checks,
    isHostedInJindoOffset: hostedOff,
    maxWidthOffset: maxWOff
  )
}

private func resolveAirDropReadyLayout(
  _ bodyType: Any.Type, totalSize: Int
) -> (outerTagOffset: Int, innerHStackTagOffset: Int, edgesOffset: Int, insetsOffset: Int)? {
  guard String(reflecting: bodyType).hasPrefix("SwiftUI._ConditionalContent<") else { return nil }
  let branches = genericTypeArguments(bodyType, count: 2)
  let payloadSize = max(typeLayoutSize(branches[0]), typeLayoutSize(branches[1]))
  let outerTagOffset = payloadSize
  guard totalSize == payloadSize + 1, outerTagOffset >= 0, outerTagOffset + 1 <= totalSize else {
    return nil
  }

  let trueContent = branches[0]
  guard String(reflecting: trueContent).hasPrefix("SwiftUI.ModifiedContent<"),
    let modField = fieldInfo(trueContent, "modifier"),
    String(reflecting: modField.1) == "SwiftUI._PaddingLayout",
    let edgesField = fieldInfo(modField.1, "edges"), edgesField.1 == Edge.Set.self,
    let insetsField = fieldInfo(modField.1, "insets"), insetsField.1 == EdgeInsets?.self
  else { return nil }

  let edgesOffset = modField.0 + edgesField.0
  let insetsOffset = modField.0 + insetsField.0
  guard edgesOffset >= 0, insetsOffset >= 0,
    edgesOffset % MemoryLayout<Edge.Set>.alignment == 0,
    insetsOffset % MemoryLayout<EdgeInsets?>.alignment == 0,
    edgesOffset + MemoryLayout<Edge.Set>.size <= totalSize,
    insetsOffset + MemoryLayout<EdgeInsets?>.size <= totalSize
  else { return nil }

  // Locate the inner top-row HStack's _ConditionalContent tag:
  //   tag == 0: stacked VStack(icon, description) + optional 70x70 preview (safe at 416pt, top=16)
  //   tag == 1: horizontal HStack(icon, description, preview) (needs top >= notchHeight + 12)
  guard
    let innerCond = resolveDynamicPath(
      trueContent, ["content", "_tree", "content", "content", ".0", "_tree", "content"]),
    String(reflecting: innerCond.type).hasPrefix("SwiftUI._ConditionalContent<")
  else { return nil }
  let innerBranches = genericTypeArguments(innerCond.type, count: 2)
  let innerCondSize = typeLayoutSize(innerCond.type)
  let innerPayload = max(typeLayoutSize(innerBranches[0]), typeLayoutSize(innerBranches[1]))
  let innerTagOffset = innerCond.offset + innerPayload
  guard innerCondSize == innerPayload + 1,
    innerTagOffset >= 0, innerTagOffset + 1 <= totalSize
  else { return nil }

  return (outerTagOffset, innerTagOffset, edgesOffset, insetsOffset)
}

@discardableResult
private func applyAirDropPlatterWidthInMemory(
  _ out: UnsafeMutableRawPointer,
  plan: AirDropPlatterPatchPlan,
  targetWidth: CGFloat?
) -> CGFloat? {
  for check in plan.tagChecks {
    guard out.load(fromByteOffset: check.offset, as: UInt8.self) == check.expected else {
      return nil
    }
  }
  guard out.load(fromByteOffset: plan.isHostedInJindoOffset, as: Bool.self) else { return nil }
  let widthPtr = out.advanced(by: plan.maxWidthOffset).assumingMemoryBound(to: CGFloat.self)
  let current = widthPtr.pointee
  guard let target = targetWidth, current >= 200, current < target else {
    return current
  }
  widthPtr.pointee = target
  return target
}

@discardableResult
func applyAirDropReadyLayoutInMemory(
  _ out: UnsafeMutableRawPointer,
  outerTagOffset: Int,
  innerHStackTagOffset: Int,
  edgesOffset: Int,
  insetsOffset: Int,
  notch: CGSize,
  platterWidth: CGFloat
) -> Bool {
  // Tag 0 selects the macOS liveActivitiesUI VStack branch of AirDropModernReadyForOpenView.
  guard out.load(fromByteOffset: outerTagOffset, as: UInt8.self) == 0 else { return false }
  let innerTag = out.load(fromByteOffset: innerHStackTagOffset, as: UInt8.self)
  let requiredWingWidth = notch.width + airDropCompactWingSpan
  // Compact Wing-Split (416 x 152pt on 220pt notch): when AirDropPlatter widened the
  // card to >= notchWidth + 196pt AND the top HStack uses the stacked VStack(icon, desc)
  // + preview layout (innerTag == 0), the icon sits in the left wing, the 70x70 preview
  // sits in the right wing, and the title starts at y = 53pt below the 38pt notch.
  if innerTag == 0 && platterWidth >= requiredWingWidth - 1.0 {
    return false
  }
  // Fallback (horizontal single-row branch or un-widened card on a notched display):
  // lift top padding below the physical camera notch so text/icon never clip.
  let edges = out.advanced(by: edgesOffset).assumingMemoryBound(to: Edge.Set.self).pointee
  guard edges.contains(.top) else { return false }
  let insetsPtr = out.advanced(by: insetsOffset).assumingMemoryBound(to: EdgeInsets?.self)
  guard var insets = insetsPtr.pointee else { return false }
  let targetTop = max(insets.top, notch.height + ProviderConstants.notchClearance)
  guard targetTop > insets.top else { return false }
  insets.top = targetTop
  insetsPtr.pointee = insets
  return true
}

private func prepareAirDropHooks<P: View, R: View>(
  platterType: P.Type, readyType: R.Type
) -> Int32 {
  if !airDropInstalledSlots.isEmpty { return 1 }
  guard
    let pPlan = resolveAirDropPlatterPlan(
      P.Body.self, baseOffset: 0, totalSize: MemoryLayout<P.Body>.size, checks: []),
    let obsSizeEnvOffset = nestedFieldOffset(
      readyType, ["_jindoObstructionSize"], Environment<CGSize>.self),
    let hostedInJindoOffset = nestedFieldOffset(readyType, ["isHostedInJindo"], Bool.self),
    let layout = resolveAirDropReadyLayout(R.Body.self, totalSize: MemoryLayout<R.Body>.size),
    let req = dlsym(UnsafeMutableRawPointer(bitPattern: -2), "$s7SwiftUI4ViewP4body4BodyQzvgTq")
  else { return -3 }

  let rPlan = AirDropReadyPatchPlan(
    obsSizeEnvOffset: obsSizeEnvOffset,
    hostedInJindoOffset: hostedInJindoOffset,
    outerTagOffset: layout.outerTagOffset,
    innerHStackTagOffset: layout.innerHStackTagOffset,
    edgesOffset: layout.edgesOffset,
    insetsOffset: layout.insetsOffset
  )

  let readySlot = witnessTable(readyType) + 6
  let platterSlot = witnessTable(platterType) + 6
  guard isWritableRegion(readySlot, bytes: MemoryLayout<UInt>.size),
    isWritableRegion(platterSlot, bytes: MemoryLayout<UInt>.size)
  else { return -4 }

  let discriminator = req.load(as: UInt32.self) >> 16
  let readyReplacement = prepareWitnessBody(8, readySlot, discriminator)
  let platterReplacement = prepareWitnessBody(9, platterSlot, discriminator)
  guard readyReplacement != 0, platterReplacement != 0 else { return -5 }

  airDropPlatterPlan = pPlan
  airDropReadyPlan = rPlan
  airDropPlatterHandler = { _, out in
    guard let plan = airDropPlatterPlan else { return }
    let targetWidth = activeAirDropPlatterNotch().map {
      compactAirDropTargetWidth(notchWidth: $0.width, centeredDisplayWidth: $0.centeredDisplayWidth)
    }
    if let applied = applyAirDropPlatterWidthInMemory(out, plan: plan, targetWidth: targetWidth) {
      airDropLastPlatterWidth.withLock { $0 = applied }
    }
  }
  airDropReadyHandler = { native, out in
    guard let plan = airDropReadyPlan else { return }
    guard native.load(fromByteOffset: plan.hostedInJindoOffset, as: Bool.self) else { return }
    let obsSize = native.advanced(by: plan.obsSizeEnvOffset)
      .assumingMemoryBound(to: Environment<CGSize>.self).pointee.wrappedValue
    guard let notch = airDropCutoutNotch(obsSize) else { return }
    let platterWidth = airDropLastPlatterWidth.withLock { $0 }
    applyAirDropReadyLayoutInMemory(
      out,
      outerTagOffset: plan.outerTagOffset,
      innerHStackTagOffset: plan.innerHStackTagOffset,
      edgesOffset: plan.edgesOffset,
      insetsOffset: plan.insetsOffset,
      notch: notch,
      platterWidth: platterWidth
    )
  }

  airDropInstalledSlots = [
    (readySlot, readySlot.pointee, readyReplacement),
    (platterSlot, platterSlot.pointee, platterReplacement),
  ]
  readySlot.pointee = readyReplacement
  platterSlot.pointee = platterReplacement
  return 1
}

func installAirDropPatches() -> Int32 {
  guard let platter = _typeByName(airDropPlatterMangle) as? any View.Type,
    let ready = _typeByName(airDropReadyForOpenMangle) as? any View.Type
  else { return -2 }
  func openPlatter<P: View>(_ p: P.Type) -> Int32 {
    func openReady<R: View>(_ r: R.Type) -> Int32 {
      prepareAirDropHooks(platterType: p, readyType: r)
    }
    return openReady(ready)
  }
  return openPlatter(platter)
}

@_cdecl("mi_airdrop_enable") public func enableAirDrop() -> Int32 {
  guard rightBuild(),
    Bundle.main.executablePath
      == "/System/Library/CoreServices/AirDropUI.app/Contents/MacOS/AirDropUI"
  else { return -1 }
  DispatchQueue.main.async {
    let result = installAirDropPatches()
    airDropReadiness.withLock { $0 = result }
  }
  return 0
}

@_cdecl("mi_airdrop_status") public func airDropStatus() -> Int32 {
  airDropReadiness.withLock { $0 }
}

@_cdecl("mi_airdrop_body_result") public func adjustAirDropBody(
  _ native: UnsafeRawPointer, _ out: UnsafeMutableRawPointer
) {
  airDropReadyHandler?(native, out)
}

@_cdecl("mi_airdrop_platter_body_result") public func adjustAirDropPlatterBody(
  _ native: UnsafeRawPointer, _ out: UnsafeMutableRawPointer
) {
  airDropPlatterHandler?(native, out)
}

#if MACISLAND_TESTING
@_cdecl("mi_airdrop_self_test") public func runAirDropSelfTest() -> Int32 {
  let first = installAirDropPatches()
  let second = installAirDropPatches()
  guard first == 1, second == 1 else { return -1 }

  let macBookNotch = [CGSize(width: 220, height: 38)]
  guard matchAirDropNotch(obstructionSize: CGSize(width: 222, height: 40), notchSizes: macBookNotch)
      == CGSize(width: 220, height: 38),
    matchAirDropNotch(obstructionSize: CGSize(width: 222, height: 56), notchSizes: macBookNotch)
      == CGSize(width: 220, height: 38),
    matchAirDropNotch(obstructionSize: CGSize(width: 59, height: 32), notchSizes: macBookNotch) == nil,
    matchAirDropNotch(obstructionSize: CGSize(width: 126, height: 37), notchSizes: macBookNotch) == nil,
    matchAirDropNotch(obstructionSize: .zero, notchSizes: macBookNotch) == nil,
    compactAirDropTargetWidth(notchWidth: 220, centeredDisplayWidth: 1800) == 416
  else { return -10 }

  // Verify AirDropPlatter width mutation in memory (274 -> 416, 234 -> 416, non-Jindo untouched).
  guard let pPlan = airDropPlatterPlan else { return -11 }
  var platterBuf = [UInt8](repeating: 0, count: max(pPlan.maxWidthOffset + 8, 128))
  for check in pPlan.tagChecks {
    platterBuf[check.offset] = check.expected
  }
  let platterOk = platterBuf.withUnsafeMutableBytes { rawBuf -> Bool in
    guard let base = rawBuf.baseAddress else { return false }
    base.storeBytes(of: true, toByteOffset: pPlan.isHostedInJindoOffset, as: Bool.self)
    base.storeBytes(of: CGFloat(274.0), toByteOffset: pPlan.maxWidthOffset, as: CGFloat.self)
    let widened = applyAirDropPlatterWidthInMemory(base, plan: pPlan, targetWidth: 416.0)
    guard widened == 416.0,
      base.load(fromByteOffset: pPlan.maxWidthOffset, as: CGFloat.self) == 416.0
    else { return false }

    // External display (targetWidth == nil) keeps stock 274pt.
    base.storeBytes(of: CGFloat(274.0), toByteOffset: pPlan.maxWidthOffset, as: CGFloat.self)
    let external = applyAirDropPlatterWidthInMemory(base, plan: pPlan, targetWidth: nil)
    guard external == 274.0,
      base.load(fromByteOffset: pPlan.maxWidthOffset, as: CGFloat.self) == 274.0
    else { return false }

    // Non-Jindo banner leaves width untouched.
    base.storeBytes(of: false, toByteOffset: pPlan.isHostedInJindoOffset, as: Bool.self)
    let nonJindo = applyAirDropPlatterWidthInMemory(base, plan: pPlan, targetWidth: 416.0)
    return nonJindo == nil
      && base.load(fromByteOffset: pPlan.maxWidthOffset, as: CGFloat.self) == 274.0
  }
  guard platterOk else { return -12 }

  // Verify AirDropModernReadyForOpenView inner branch + platter width behavior.
  @ViewBuilder func sampleReadyView(macLiveActivity: Bool, stacked: Bool) -> some View {
    if macLiveActivity {
      VStack(alignment: .leading, spacing: 16) {
        HStack {
          if stacked {
            VStack(alignment: .leading) {
              Text("Icon")
              Text("AirDrop")
            }
            Text("Preview")
          } else {
            Text("Icon")
            Text("AirDrop")
            Text("Preview")
          }
        }
        Text("Buttons")
      }.padding(.all, 16)
    } else {
      HStack(spacing: 12) {
        Text("AirDrop")
      }.padding(.all, 16)
    }
  }

  func verifyReady<V: View>(
    _ initial: V, platterWidth: CGFloat, expectedLifted: Bool, expectedTop: CGFloat
  ) -> Bool {
    guard let layout = resolveAirDropReadyLayout(V.self, totalSize: MemoryLayout<V>.size) else {
      return false
    }
    var box = initial
    return withUnsafeMutablePointer(to: &box) { ptr -> Bool in
      let raw = UnsafeMutableRawPointer(ptr)
      let lifted = applyAirDropReadyLayoutInMemory(
        raw,
        outerTagOffset: layout.outerTagOffset,
        innerHStackTagOffset: layout.innerHStackTagOffset,
        edgesOffset: layout.edgesOffset,
        insetsOffset: layout.insetsOffset,
        notch: CGSize(width: 220, height: 38),
        platterWidth: platterWidth
      )
      guard lifted == expectedLifted else { return false }
      if expectedLifted || raw.load(fromByteOffset: layout.outerTagOffset, as: UInt8.self) == 0 {
        let insets = raw.advanced(by: layout.insetsOffset)
          .assumingMemoryBound(to: EdgeInsets?.self).pointee
        return insets == EdgeInsets(top: expectedTop, leading: 16, bottom: 16, trailing: 16)
      }
      return true
    }
  }

  guard
    // Stacked branch + widened 416pt platter -> Compact Wing-Split keeps top=16pt!
    verifyReady(sampleReadyView(macLiveActivity: true, stacked: true),
                platterWidth: 416, expectedLifted: false, expectedTop: 16),
    // Stacked branch + un-widened 274pt platter -> fallback lifts top=50pt!
    verifyReady(sampleReadyView(macLiveActivity: true, stacked: true),
                platterWidth: 274, expectedLifted: true, expectedTop: 50),
    // Horizontal single-row branch (tag == 1) -> always lifts top=50pt!
    verifyReady(sampleReadyView(macLiveActivity: true, stacked: false),
                platterWidth: 416, expectedLifted: true, expectedTop: 50),
    // Non-macOS branch (outer tag == 1) -> untouched.
    verifyReady(sampleReadyView(macLiveActivity: false, stacked: true),
                platterWidth: 416, expectedLifted: false, expectedTop: 16)
  else { return -13 }

  return 1
}
#endif
