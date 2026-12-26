import SwiftUI

/// Apple supplies artwork, metadata, a spacer and a trailing accessory in this order.
/// The enclosing view owns the native header tap target, timeline and transport row.
struct NotchMusicHeader: Layout {
  let cutoutWidth: CGFloat
  let cutoutHeight: CGFloat

  private func positions(width: CGFloat?, subviews: Subviews) -> MusicHeaderFrames {
    let art = subviews[0].sizeThatFits(.unspecified)
    let accessory = subviews[3].sizeThatFits(.unspecified)
    recordMeasuredMusicWingContent(max(art.width, accessory.width))
    let idealMetadata = subviews[1].sizeThatFits(.unspecified)
    let idealWidth = max(idealMetadata.width, cutoutWidth + 2 * max(art.width, accessory.width))
    let width = width.flatMap { $0.isFinite ? max($0, 0) : nil } ?? idealWidth
    let textWidth = min(width, cutoutWidth)
    let text = subviews[1].sizeThatFits(ProposedViewSize(width: textWidth, height: nil))
    let gap = max(0, subviews[0].spacing.distance(to: subviews[1].spacing, along: .vertical))
    return MusicHeaderFrames(
      width: width, cutout: CGSize(width: cutoutWidth, height: cutoutHeight),
      artwork: art, textHeight: text.height, trailing: accessory, gap: gap)
  }

  func sizeThatFits(proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) -> CGSize {
    positions(width: proposal.width, subviews: subviews).size
  }

  func placeSubviews(
    in bounds: CGRect, proposal: ProposedViewSize, subviews: Subviews, cache: inout ()
  ) {
    let result = positions(width: bounds.width, subviews: subviews)
    for (index, rect) in [(0, result.art), (1, result.metadata), (3, result.accessory)] {
      subviews[index].place(
        at: CGPoint(x: bounds.minX + rect.minX, y: bounds.minY + rect.minY),
        anchor: .topLeading,
        proposal: ProposedViewSize(width: rect.width, height: index == 1 ? nil : rect.height))
    }
    subviews[2].place(at: bounds.origin, anchor: .topLeading, proposal: .zero)
  }
}
