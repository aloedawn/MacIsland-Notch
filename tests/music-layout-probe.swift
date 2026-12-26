import CoreGraphics

@main
struct MusicLayoutProbe {
  static func main() {
    let frame = CGRect(x: -1600, y: 0, width: 1600, height: 1000)
    let left = CGRect(x: -1600, y: 962, width: 690, height: 38)
    let right = CGRect(x: -690, y: 962, width: 690, height: 38)
    let notch = ScreenNotch.geometry(frame: frame, left: left, right: right, height: 38)!
    precondition(notch == ScreenNotch(width: 220, height: 38, centeredDisplayWidth: 1600))
    precondition(ScreenNotch.geometry(frame: frame, left: left, right: right, height: 0) == nil)
    precondition(ScreenNotch.geometry(frame: frame, left: right, right: left, height: 38) == nil)
    precondition(ScreenNotch.matches(notch.size, obstruction: CGSize(width: 222, height: 40)))
    let extended = CGSize(width: 222, height: 56)
    precondition(!ScreenNotch.matches(notch.size, obstruction: extended))
    precondition(ScreenNotch.matches(notch.size, obstruction: extended, clearance: 16))
    precondition(!ScreenNotch.matches(notch.size, obstruction: CGSize(width: CGFloat.nan, height: 40)))

    func layout(_ width: CGFloat, _ accessoryHeight: CGFloat) -> MusicHeaderFrames {
      MusicHeaderFrames(
        width: width, cutout: notch.size, artwork: CGSize(width: 52, height: 52),
        textHeight: 36, trailing: CGSize(width: 48, height: accessoryHeight), gap: 4)
    }
    let wide = layout(390, 36)
    precondition(wide.art.minX == 0 && wide.accessory.maxX == 390)
    precondition(wide.metadata.midX == 195 && wide.metadata.minY >= 42)
    for width: CGFloat in [90, 100, 280, 324, 390] {
      for height: CGFloat in [36, 80] {
        let result = layout(width, height)
        precondition(!result.art.intersects(result.accessory))
        precondition(!result.metadata.intersects(result.art))
        precondition(!result.metadata.intersects(result.accessory))
        precondition(result.size.height == max(result.metadata.maxY, result.art.maxY, result.accessory.maxY))
      }
    }
    let narrow = layout(90, 80)
    precondition(narrow.art.minY == 38 && narrow.accessory.minY == narrow.art.maxY)
    precondition(narrow.metadata.minY == narrow.accessory.maxY + 4)
  }
}
