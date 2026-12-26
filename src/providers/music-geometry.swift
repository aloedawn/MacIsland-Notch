import CoreGraphics

struct MusicHeaderFrames {
  let size: CGSize
  let art: CGRect
  let metadata: CGRect
  let accessory: CGRect

  init(width: CGFloat, cutout: CGSize, artwork: CGSize, textHeight: CGFloat, trailing: CGSize, gap: CGFloat) {
    let wing = max(0, (width - cutout.width) / 2)
    let fits = max(artwork.width, trailing.width) <= wing + 0.5
    let stacked = !fits && artwork.width + trailing.width > width
    let textTop = cutout.height + gap
    let artY: CGFloat
    if fits {
      artY = max(cutout.height, textTop + (textHeight - artwork.height) / 2)
    } else {
      artY = cutout.height + (stacked ? 0 : max(0, trailing.height - artwork.height) / 2)
    }
    art = CGRect(origin: CGPoint(x: 0, y: artY), size: artwork)
    let trailingY = stacked ? art.maxY : art.midY - trailing.height / 2
    accessory = CGRect(
      origin: CGPoint(x: max(0, width - trailing.width), y: max(fits ? 0 : cutout.height, trailingY)),
      size: trailing)
    // When neither wing fits, the title must clear both items, including a taller accessory.
    let textY = fits ? max(textTop, art.midY - textHeight / 2) : max(art.maxY, accessory.maxY) + gap
    metadata = CGRect(x: fits ? wing : 0, y: textY, width: min(width, cutout.width), height: textHeight)
    size = CGSize(width: width, height: max(art.maxY, accessory.maxY, metadata.maxY))
  }
}
