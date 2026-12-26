#import <AppKit/AppKit.h>
#import <QuartzCore/QuartzCore.h>
#include <math.h>

CATransform3D MacIslandDetachedBubbleTransform(CGRect frame, CGPoint anchor, NSRect cutout, CGFloat diameter);
bool MacIslandIsMenuBarAgent(void) { return false; }

void MacIslandTrackBubbleSceneForTesting(CALayer *scene, NSScreen *screen);
@interface BubbleScreen : NSObject
@end
@implementation BubbleScreen
- (BOOL)isKindOfClass:(Class)cls { return cls == NSScreen.class || [super isKindOfClass:cls]; }
- (NSRect)frame { return NSMakeRect(0, 0, 1800, 1169); }
- (NSEdgeInsets)safeAreaInsets { return NSEdgeInsetsMake(38, 0, 0, 0); }
- (NSRect)auxiliaryTopLeftArea { return NSMakeRect(0, 1131, 790, 38); }
- (NSRect)auxiliaryTopRightArea { return NSMakeRect(1010, 1131, 790, 38); }
@end

static int failures;
#define CHECK(cond, msg) do { if (!(cond)) { failures++; fprintf(stderr, "FAIL: %s\n", msg); } } while (0)

static CGRect applied(CGRect frame, CGPoint anchor, CATransform3D t) {
    CALayer *layer = [CALayer layer];
    layer.anchorPoint = anchor;
    layer.bounds = CGRectMake(0, 0, frame.size.width, frame.size.height);
    layer.position = CGPointMake(frame.origin.x + anchor.x * frame.size.width,
                                 frame.origin.y + anchor.y * frame.size.height);
    layer.transform = t;
    return layer.frame;
}

int main(void) {
    @autoreleasepool {
        NSRect cutout = NSMakeRect(790, 1131, 220, 38);
        CGPoint center = CGPointMake(0.5, 0.5);
        // Right-hand bubble: shrinks to 32pt, keeps its island-facing edge and vertical center.
        CGRect right = CGRectMake(1048.5, 0, 38.1, 38.1);
        CGRect r = applied(right, center, MacIslandDetachedBubbleTransform(right, center, cutout, 32));
        CHECK(fabs(r.size.width - 32) < 0.1 && fabs(r.size.height - 32) < 0.1, "right size");
        CHECK(fabs(CGRectGetMinX(r) - 1048.5) < 0.01, "right keeps inner edge");
        CHECK(fabs(CGRectGetMidY(r) - CGRectGetMidY(right)) < 0.01, "right keeps vertical center");
        NSScreen *screen = (NSScreen *)[BubbleScreen new];
        CALayer *parent = [CALayer layer], *item = [CALayer layer];
        item.frame = right;
        [parent addSublayer:item];
        MacIslandTrackBubbleSceneForTesting(parent, screen);
        CHECK(fabs(item.sublayerTransform.m11 - 32.0 / 38) < 0.001, "tracked");
        MacIslandTrackBubbleSceneForTesting(nil, nil);
        CHECK(CATransform3DIsIdentity(item.sublayerTransform), "restored after display change");
        MacIslandTrackBubbleSceneForTesting(parent, screen);
        item.sublayerTransform = CATransform3DMakeScale(0.7, 0.7, 1);
        MacIslandTrackBubbleSceneForTesting(nil, nil);
        CHECK(fabs(item.sublayerTransform.m11 - 0.7) < 0.001, "native transform preserved");
        // Same result for a layer anchored at its origin.
        CGPoint origin = CGPointZero;
        CGRect o = applied(right, origin, MacIslandDetachedBubbleTransform(right, origin, cutout, 32));
        CHECK(CGRectEqualToRect(CGRectIntegral(o), CGRectIntegral(r)), "anchor independent");
        // Left-hand bubble keeps its right edge.
        CGRect left = CGRectMake(740, 0, 38.1, 38.1);
        CGRect l = applied(left, center, MacIslandDetachedBubbleTransform(left, center, cutout, 32));
        CHECK(fabs(CGRectGetMaxX(l) - CGRectGetMaxX(left)) < 0.01, "left keeps inner edge");
        // Hover growth keeps the same factor, so the scaled size follows it smoothly.
        CGRect hover = CGRectMake(1047, -1.5, 41, 41);
        CGRect h = applied(hover, center, MacIslandDetachedBubbleTransform(hover, center, cutout, 32));
        CHECK(fabs(h.size.width - 41 * 32.0 / 38) < 0.01, "hover keeps factor");
        CHECK(fabs(CGRectGetMidY(h) - CGRectGetMidY(hover)) < 0.01, "hover keeps vertical center");
        // Not a detached bubble: island body, wide pill, over the cutout, below the pill, empty.
        CGRect skips[] = {
            CGRectMake(758.2, 0, 290.6, 38.4),
            CGRectMake(1048.5, 0, 112, 38.1),
            CGRectMake(980, 0, 38.1, 38.1),
            CGRectMake(1048.5, 40, 38.1, 38.1),
            CGRectMake(1048.5, 0, 0, 0),
        };
        for (size_t i = 0; i < sizeof skips / sizeof *skips; i++)
            CHECK(CATransform3DIsIdentity(MacIslandDetachedBubbleTransform(skips[i], center, cutout, 32)), "skip");
    }
    if (failures) return 1;
    puts("bubble=ok");
    return 0;
}
