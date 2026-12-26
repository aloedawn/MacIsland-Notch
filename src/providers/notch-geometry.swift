import CoreGraphics

/// Dimensions in screen points, shared by AppKit and the Catalyst provider.
struct ScreenNotch: Equatable {
  let width: CGFloat
  let height: CGFloat
  let centeredDisplayWidth: CGFloat

  var size: CGSize { CGSize(width: width, height: height) }

  static func geometry(frame: CGRect, left: CGRect, right: CGRect, height: CGFloat) -> Self? {
    guard height.isFinite, height > 0, left.width > 0, right.width > 0,
      left.maxX >= frame.minX, right.minX <= frame.maxX
    else { return nil }
    let width = right.minX - left.maxX
    let mid = left.maxX + width * 0.5
    let span = 2 * min(mid - frame.minX, frame.maxX - mid)
    guard width.isFinite, width > 0, span.isFinite, span >= width else { return nil }
    return Self(width: width, height: height, centeredDisplayWidth: span)
  }

  // The system publishes a slightly padded obstruction. AirDrop can also add clearance.
  static func matches(_ size: CGSize, obstruction: CGSize, clearance: CGFloat = 0) -> Bool {
    guard size.width > 0, size.height > 0, obstruction.width > 0, obstruction.height > 0,
      abs(size.width - obstruction.width) <= 4
    else { return false }
    let delta = obstruction.height - size.height
    return abs(delta) <= 4 || (clearance > 0 && abs(delta - clearance) <= 4)
  }
}
