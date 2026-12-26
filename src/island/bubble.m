#import "notch-layout.h"
#import <QuartzCore/QuartzCore.h>
#import <objc/runtime.h>

// Dual-activity mitosis draws the second activity as a detached circular
// bubble beside the island. MenuBarAgent sizes it to the full pill height (the
// notch height), and there is no setting for the bubble alone: the same pill
// height also sizes the notched island. So the bubble is drawn smaller here
// while it sits beside the island, leaving native bounds, positions, springs
// and scene settings untouched.
//
// The bubble is a stack of transparent sibling display items (glass, rim, gain
// map, content) directly under the island's full-screen scene layer, plus one
// inside the native merge (gaussianBlur + alphaThreshold) group, all sharing one
// frame outside the camera cutout. Their visible material lives in their
// children, so each item's sublayerTransform scales it. MenuBarAgent drives
// these items' transform, bounds and position for hover, lean and springs, but
// never their sublayerTransform, so the two compose instead of fighting.
//
// The scale is one constant factor (resting pill height to the target), so it
// follows native hover growth and spring geometry continuously. It is judged
// on every geometry write and every insertion under the scene, and eased back
// only when the item stops looking like a bubble beside the island (a merge
// into the island or an expansion). Event regions keep their native size, so
// clicks just outside the smaller circle still reach it.

static void (*originalSetBounds)(id, SEL, CGRect);
static void (*originalSetPosition)(id, SEL, CGPoint);
static void (*originalSetFrame)(id, SEL, CGRect);
static void (*originalAddSublayer)(id, SEL, CALayer *);
static void (*originalInsertAtIndex)(id, SEL, CALayer *, unsigned);
static void (*originalInsertBelow)(id, SEL, CALayer *, CALayer *);
static void (*originalInsertAbove)(id, SEL, CALayer *, CALayer *);
// MenuBarAgent's MBGated_ layer subclasses drop property writes made outside
// their own update pass, so writes go through CALayer's own implementations.
static void (*baseSetSublayerTransform)(id, SEL, CATransform3D);
static void (*baseAddAnimation)(id, SEL, CAAnimation *, NSString *);
static char bubbleScaledKey;
static char bubbleParentKey;
static NSString *const MacIslandBubbleAnimationKey = @"MacIslandDetachedBubble";

// The display link only reads the atomic association. Reconcile membership
// and rollback on the main queue, without retaining windows or their layers.
static NSHashTable<CALayer *> *bubbleParents;
static NSHashTable<CALayer *> *scaledItems;

static BOOL isTrackedParent(CALayer *parent) {
    return parent && objc_getAssociatedObject(parent, &bubbleParentKey) != nil;
}

static BOOL hasMergeFilters(CALayer *layer) {
    BOOL blur = NO, threshold = NO;
    for (id filter in layer.filters) {
        id type = [filter valueForKey:@"type"];
        blur |= [type isEqual:@"gaussianBlur"];
        threshold |= [type isEqual:@"alphaThreshold"];
    }
    return blur && threshold;
}

// The camera cutout in the coordinates of a full-screen island scene layer.
static BOOL sceneCutout(CALayer *scene, NSRect *cutoutOut) {
    id screen = scene ? objc_getAssociatedObject(scene, &bubbleParentKey) : nil;
    if (![screen isKindOfClass:NSScreen.class]) return NO;
    NSRect cutout;
    if (!MacIslandScreenNotchCutout(screen, &cutout)) return NO;
    cutout.origin.x -= NSMinX(((NSScreen *)screen).frame);
    *cutoutOut = cutout;
    return YES;
}

// The sublayerTransform that draws a bubble item's children at the target
// diameter, or identity when the frame is not a bubble beside the island.
// sublayerTransform applies about the anchor point in the item's own space.
__attribute__((visibility("hidden")))
CATransform3D MacIslandDetachedBubbleTransform(CGRect frame, CGPoint anchor, NSRect cutout, CGFloat diameter) {
    CGFloat width = frame.size.width, height = frame.size.height, pill = cutout.size.height;
    // Hover scales and leans the bubble through its own geometry, and the
    // split spring grows it from a smaller size, so accept the whole family of
    // near-square shapes centered on the pill rather than only the resting frame.
    BOOL roundish = height >= 4 && width <= height * 1.25 + 1 && height <= pill + 12;
    BOOL onPill = fabs(CGRectGetMidY(frame) - pill / 2) <= 8;
    BOOL right = CGRectGetMinX(frame) >= NSMaxX(cutout) - 0.5;
    BOOL left = CGRectGetMaxX(frame) <= NSMinX(cutout) + 0.5;
    if (pill <= diameter || !roundish || !onPill || !(left || right)) return CATransform3DIdentity;
    CGFloat scale = diameter / pill;
    // Hold the edge facing the island and the vertical center, so the gap to
    // the island stays native and the bubble stays centered on the pill.
    CGPoint fixed = CGPointMake(right ? 0 : width, height / 2);
    CGFloat tx = (fixed.x - anchor.x * width) * (1 - scale);
    CGFloat ty = (fixed.y - anchor.y * height) * (1 - scale);
    return CATransform3DScale(CATransform3DMakeTranslation(tx, ty, 0), scale, scale, 1);
}

static CGRect nativeFrame(CALayer *layer) {
    CGRect bounds = layer.bounds;
    CGPoint position = layer.position, anchor = layer.anchorPoint;
    return CGRectMake(position.x - anchor.x * bounds.size.width, position.y - anchor.y * bounds.size.height,
                      bounds.size.width, bounds.size.height);
}

static void updateBubbleItem(CALayer *layer) {
    if ([layer.name hasPrefix:@"EventRegionViewDisplayItem-"]) return;
    NSValue *lastWrite = objc_getAssociatedObject(layer, &bubbleScaledKey);
    BOOL scaled = lastWrite != nil;
    CATransform3D target = CATransform3DIdentity;
    NSRect cutout;
    CALayer *scene = layer.superlayer;
    if (sceneCutout(scene, &cutout))
        target = MacIslandDetachedBubbleTransform(nativeFrame(layer), layer.anchorPoint, cutout,
                                                  MacIslandDetachedBubbleDiameter);
    BOOL wantsScale = !CATransform3DIsIdentity(target);
    if (!wantsScale && !scaled) return;
    CATransform3D current = layer.sublayerTransform;
    // Never take over a sublayerTransform MenuBarAgent set itself.
    if (scaled && !CATransform3DEqualToTransform(current, lastWrite.CATransform3DValue)) {
        objc_setAssociatedObject(layer, &bubbleScaledKey, nil, OBJC_ASSOCIATION_RETAIN_NONATOMIC);
        [scaledItems removeObject:layer];
        return;
    }
    if (!scaled && !CATransform3DIsIdentity(current)) return;
    if (CATransform3DEqualToTransform(current, target)) {
        if (!wantsScale) objc_setAssociatedObject(layer, &bubbleScaledKey, nil, OBJC_ASSOCIATION_RETAIN_NONATOMIC);
        return;
    }
    [CATransaction begin];
    [CATransaction setDisableActions:YES];
    baseSetSublayerTransform(layer, @selector(setSublayerTransform:), target);
    if (scaled && !wantsScale) {
        // Merging or expanding: ease back to native size alongside the spring.
        CABasicAnimation *animation = [CABasicAnimation animationWithKeyPath:@"sublayerTransform"];
        animation.fromValue = [NSValue valueWithCATransform3D:current];
        animation.toValue = [NSValue valueWithCATransform3D:target];
        animation.duration = 0.25;
        animation.timingFunction = [CAMediaTimingFunction functionWithName:kCAMediaTimingFunctionEaseOut];
        baseAddAnimation(layer, @selector(addAnimation:forKey:), animation, MacIslandBubbleAnimationKey);
    } else if (wantsScale && !scaled && [layer animationForKey:MacIslandBubbleAnimationKey]) {
        // Back beside the island before an ease-out finished: drop it so the
        // scale lands at once instead of animating from a stale value.
        [layer removeAnimationForKey:MacIslandBubbleAnimationKey];
    }
    [CATransaction commit];
    if (wantsScale) [scaledItems addObject:layer];
    else [scaledItems removeObject:layer];
    objc_setAssociatedObject(layer, &bubbleScaledKey, wantsScale ? [NSValue valueWithCATransform3D:target] : nil,
                             OBJC_ASSOCIATION_RETAIN_NONATOMIC);
}

static void refreshChildren(CALayer *parent) {
    for (CALayer *child in [parent.sublayers copy]) updateBubbleItem(child);
}

static void layerChanged(CALayer *layer) {
    if (!layer || !isTrackedParent(layer.superlayer)) return;
    if (NSThread.isMainThread) {
        updateBubbleItem(layer);
        return;
    }
    __weak CALayer *weakLayer = layer;
    dispatch_async(dispatch_get_main_queue(), ^{
        CALayer *strong = weakLayer;
        if (strong && isTrackedParent(strong.superlayer)) updateBubbleItem(strong);
    });
}

static void hookedSetBounds(CALayer *layer, SEL selector, CGRect bounds) {
    originalSetBounds(layer, selector, bounds);
    layerChanged(layer);
}
static void hookedSetPosition(CALayer *layer, SEL selector, CGPoint position) {
    originalSetPosition(layer, selector, position);
    layerChanged(layer);
}
static void hookedSetFrame(CALayer *layer, SEL selector, CGRect frame) {
    originalSetFrame(layer, selector, frame);
    layerChanged(layer);
}
// A display item can get its geometry before it joins the scene (expansion
// and re-split rebuild items), so judge it again once it is inserted.
static void hookedAddSublayer(CALayer *parent, SEL selector, CALayer *layer) {
    originalAddSublayer(parent, selector, layer);
    layerChanged(layer);
}
static void hookedInsertAtIndex(CALayer *parent, SEL selector, CALayer *layer, unsigned index) {
    originalInsertAtIndex(parent, selector, layer, index);
    layerChanged(layer);
}
static void hookedInsertBelow(CALayer *parent, SEL selector, CALayer *layer, CALayer *sibling) {
    originalInsertBelow(parent, selector, layer, sibling);
    layerChanged(layer);
}
static void hookedInsertAbove(CALayer *parent, SEL selector, CALayer *layer, CALayer *sibling) {
    originalInsertAbove(parent, selector, layer, sibling);
    layerChanged(layer);
}

static void trackScene(CALayer *scene, NSScreen *screen, NSHashTable<CALayer *> *parents) {
    [parents addObject:scene];
    objc_setAssociatedObject(scene, &bubbleParentKey, screen, OBJC_ASSOCIATION_RETAIN);
    for (CALayer *child in [scene.sublayers copy]) {
        if (!hasMergeFilters(child)) continue;
        [parents addObject:child];
        objc_setAssociatedObject(child, &bubbleParentKey, screen, OBJC_ASSOCIATION_RETAIN);
    }
}

static void finishTracking(NSHashTable<CALayer *> *parents) {
    if (!scaledItems) scaledItems = [NSHashTable weakObjectsHashTable];
    for (CALayer *old in bubbleParents.allObjects) {
        if (![parents containsObject:old])
            objc_setAssociatedObject(old, &bubbleParentKey, nil, OBJC_ASSOCIATION_RETAIN);
    }
    bubbleParents = parents;
    for (CALayer *layer in scaledItems.allObjects) {
        if (isTrackedParent(layer.superlayer)) continue;
        NSValue *last = objc_getAssociatedObject(layer, &bubbleScaledKey);
        [CATransaction begin];
        [CATransaction setDisableActions:YES];
        [layer removeAnimationForKey:MacIslandBubbleAnimationKey];
        if (last && CATransform3DEqualToTransform(layer.sublayerTransform, last.CATransform3DValue))
            baseSetSublayerTransform(layer, @selector(setSublayerTransform:), CATransform3DIdentity);
        [CATransaction commit];
        objc_setAssociatedObject(layer, &bubbleScaledKey, nil, OBJC_ASSOCIATION_RETAIN_NONATOMIC);
        [scaledItems removeObject:layer];
    }
    for (CALayer *parent in parents.allObjects) refreshChildren(parent);
}

static void rescanBubbleParents(void) {
    NSHashTable *parents = [NSHashTable weakObjectsHashTable];
    for (NSWindow *window in NSApp.windows) {
        CALayer *scene = window.contentView.layer;
        NSScreen *screen = window.screen;
        BOOL eligible = window.visible && scene && MacIslandScreenHasNotch(screen) &&
            [NSStringFromClass(scene.class) containsString:@"MBGated_"] &&
            fabs(window.frame.size.width - screen.frame.size.width) < 1 &&
            fabs(window.frame.size.height - screen.frame.size.height) < 1;
        if (eligible) trackScene(scene, screen, parents);
    }
    finishTracking(parents);
}

static void scheduleBubbleScan(void) {
    static BOOL pending;
    if (pending) return;
    pending = YES;
    dispatch_async(dispatch_get_main_queue(), ^{
        pending = NO;
        rescanBubbleParents();
    });
}

static void loadBaseLayerSetters(void) {
    if (baseSetSublayerTransform) return;
    baseSetSublayerTransform = (void *)[CALayer instanceMethodForSelector:@selector(setSublayerTransform:)];
    baseAddAnimation = (void *)[CALayer instanceMethodForSelector:@selector(addAnimation:forKey:)];
}

static BOOL replaceLayerMethod(SEL selector, IMP replacement, void **original) {
    Method method = class_getInstanceMethod(CALayer.class, selector);
    if (!method) return NO;
    *original = (void *)method_getImplementation(method);
    method_setImplementation(method, replacement);
    return YES;
}

#ifdef MACISLAND_TESTING
void MacIslandTrackBubbleSceneForTesting(CALayer *scene, NSScreen *screen) {
    loadBaseLayerSetters();
    NSHashTable *parents = [NSHashTable weakObjectsHashTable];
    if (scene && screen) trackScene(scene, screen, parents);
    finishTracking(parents);
}
#endif

__attribute__((constructor))
static void installDetachedBubbleScale(void) {
    if (!MacIslandIsMenuBarAgent()) return;
    loadBaseLayerSetters();
    // Resolve every method before replacing any, so a missing one changes nothing.
    SEL selectors[] = {@selector(setBounds:), @selector(setPosition:), @selector(setFrame:),
                       @selector(addSublayer:), @selector(insertSublayer:atIndex:),
                       @selector(insertSublayer:below:), @selector(insertSublayer:above:)};
    for (size_t i = 0; i < sizeof selectors / sizeof *selectors; i++)
        if (!class_getInstanceMethod(CALayer.class, selectors[i])) return;
    replaceLayerMethod(@selector(setBounds:), (IMP)hookedSetBounds, (void **)&originalSetBounds);
    replaceLayerMethod(@selector(setPosition:), (IMP)hookedSetPosition, (void **)&originalSetPosition);
    replaceLayerMethod(@selector(setFrame:), (IMP)hookedSetFrame, (void **)&originalSetFrame);
    replaceLayerMethod(@selector(addSublayer:), (IMP)hookedAddSublayer, (void **)&originalAddSublayer);
    replaceLayerMethod(@selector(insertSublayer:atIndex:), (IMP)hookedInsertAtIndex, (void **)&originalInsertAtIndex);
    replaceLayerMethod(@selector(insertSublayer:below:), (IMP)hookedInsertBelow, (void **)&originalInsertBelow);
    replaceLayerMethod(@selector(insertSublayer:above:), (IMP)hookedInsertAbove, (void **)&originalInsertAbove);
    dispatch_async(dispatch_get_main_queue(), ^{
        rescanBubbleParents();
        for (NSNotificationName name in @[NSWindowDidUpdateNotification, NSWindowDidResizeNotification,
                                          NSWindowDidChangeScreenNotification,
                                          NSApplicationDidChangeScreenParametersNotification])
            [NSNotificationCenter.defaultCenter addObserverForName:name object:nil queue:NSOperationQueue.mainQueue
                                                        usingBlock:^(__unused NSNotification *note) { scheduleBubbleScan(); }];
    });
}
