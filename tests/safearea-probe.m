#import <AppKit/AppKit.h>
#import <dlfcn.h>
#import <objc/message.h>
#import <objc/runtime.h>
#include <math.h>
#include <stdio.h>
#import "notch-layout.h"

bool MacIslandIsMenuBarAgent(void) { return false; }
BOOL MacIslandShortHostAvailable(void) { return YES; }
extern BOOL MacIslandInstallSceneSettingsHooksForTesting(void);
extern void MacIslandSyncHostedSceneMaximumContentWidthForTesting(NSUserDefaults *defaults);

@interface TestDefaultsObserver : NSObject
@property(nonatomic) NSUInteger changeCount;
@property(nonatomic) double lastObservedWidth;
@end
@implementation TestDefaultsObserver
- (void)observeValueForKeyPath:(NSString *)keyPath
                      ofObject:(id)object
                        change:(NSDictionary *)__unused change
                       context:(void *)__unused context {
    _changeCount++;
    if ([object isKindOfClass:NSUserDefaults.class] && keyPath) {
        _lastObservedWidth = [(NSUserDefaults *)object doubleForKey:keyPath];
    }
}
@end

@protocol MacIslandSuiteDefaultsInit <NSObject>
- (instancetype)_initWithSuiteName:(NSString *)suite container:(NSURL *)container;
@end

@interface TestDisplayIdentity : NSObject
@property(nonatomic) uint32_t displayID;
@end
@implementation TestDisplayIdentity
@end

@interface TestFakeScreen : NSObject
@property(nonatomic) NSRect frame;
@property(nonatomic) NSEdgeInsets safeAreaInsets;
@property(nonatomic, strong) NSValue *auxLeft;
@property(nonatomic, strong) NSValue *auxRight;
@property(nonatomic, strong) NSDictionary *deviceDescription;
@end
@implementation TestFakeScreen
- (NSRect)auxiliaryTopLeftArea { return _auxLeft ? _auxLeft.rectValue : NSZeroRect; }
- (NSRect)auxiliaryTopRightArea { return _auxRight ? _auxRight.rectValue : NSZeroRect; }
- (BOOL)respondsToSelector:(SEL)aSelector {
    if (aSelector == @selector(auxiliaryTopLeftArea)) return _auxLeft != nil;
    if (aSelector == @selector(auxiliaryTopRightArea)) return _auxRight != nil;
    return [super respondsToSelector:aSelector];
}
@end

static NSArray *fakeScreens;
@interface NSScreen (MacIslandTestScreens)
@end
@implementation NSScreen (MacIslandTestScreens)
+ (NSArray<NSScreen *> *)mi_testScreens {
    return (NSArray<NSScreen *> *)fakeScreens;
}
@end

@protocol MacIslandTestSettings <NSObject>
- (id)elementViewLayoutMargins;
- (id)elementViewMinimumSize;
- (id)elementViewMaximumSize;
- (id)integratedObstructionRect;
- (id)integratedObstructionRectCoordinateSpace;
- (id)integratedObstructionCornerRadii;
- (id)hostedLayoutMargins;
- (id)hostedMinimumSize;
- (id)hostedMaximumSize;
- (NSData *)metrics;
- (id)metricsRequest;
- (void)setClientIdentifier:(id)v;
- (void)setElementKindIdentifier:(id)v;
- (void)setIntegratedLayoutMode:(id)v;
- (void)setIntegratedObstructionLocation:(id)v;
- (void)setElementViewLayoutMargins:(id)v;
- (void)setElementViewMinimumSize:(id)v;
- (void)setElementViewMaximumSize:(id)v;
- (void)setIntegratedObstructionRect:(id)v;
- (void)setIntegratedObstructionRectCoordinateSpace:(id)v;
- (void)setIntegratedObstructionCornerRadii:(id)v;
- (void)setHostedLayoutMargins:(id)v;
- (void)setHostedMinimumSize:(id)v;
- (void)setHostedMaximumSize:(id)v;
- (void)setHostedIntegratedObstructionRect:(id)v;
- (void)setHostedIntegratedObstructionRectCoordinateSpace:(id)v;
- (void)setMetrics:(NSData *)v;
- (void)setMetricsRequest:(id)v;
- (void)setDisplayConfiguration:(id)v;
@end

@protocol MacIslandTestSizeDim <NSObject>
- (instancetype)initWithMinimum:(double)min maximum:(double)max type:(NSInteger)type;
- (double)minimum;
- (double)maximum;
- (NSInteger)type;
@end

@protocol MacIslandTestEdgeInsets <NSObject>
- (instancetype)initWithTop:(double)t leading:(double)l bottom:(double)b trailing:(double)tr;
- (double)leading;
- (double)trailing;
@end

@protocol MacIslandTestItemMetrics <NSObject>
- (instancetype)initWithWidth:(id)w height:(id)h cornerRadius:(double)cr edgeInsets:(id)ei clipMargin:(double)cm scaleFactor:(double)sf;
- (id<MacIslandTestSizeDim>)widthRequest;
- (id<MacIslandTestSizeDim>)heightRequest;
- (double)cornerRadius;
- (double)scaleFactor;
@end

@protocol MacIslandTestSAMetrics <NSObject>
- (instancetype)initWithObstructionSize:(CGSize)obs obstructionTopMargin:(double)tm expandedMetricsRequest:(id)exp compactLeadingMetricsRequest:(id)cl compactTrailingMetricsRequest:(id)ct minimalMetricsRequest:(id)min;
- (CGSize)obstructionSize;
- (double)obstructionTopMargin;
- (id<MacIslandTestItemMetrics>)expandedMetricsRequest;
- (id<MacIslandTestItemMetrics>)minimalMetricsRequest;
@end

@protocol MacIslandTestActivityMetrics <NSObject>
- (instancetype)initWithLockScreenMetrics:(id)ls systemApertureMetrics:(id)sa ambientMetrics:(id)amb;
- (id<MacIslandTestSAMetrics>)systemApertureMetrics;
@end

typedef struct { uint64_t w0; uint64_t w1; } ProbeSwiftData;
typedef struct { void *meta; uint64_t state; } ProbeMetaResp;
typedef __attribute__((swiftcall)) ProbeMetaResp (*ProbeMetaFn)(uint64_t req);
typedef __attribute__((swiftcall)) ProbeSwiftData (*ProbeEncodeFn)(
    void *obj,
    __attribute__((swift_context)) void *coderMeta,
    __attribute__((swift_error_result)) void **err
);
typedef __attribute__((swiftcall)) void *(*ProbeDecodeFn)(
    void *targetMeta, uint64_t w0, uint64_t w1, void *genericMeta,
    __attribute__((swift_context)) void *coderMeta,
    __attribute__((swift_error_result)) void **err
);
typedef __attribute__((swiftcall)) void *(*ProbeDataToNSDataFn)(uint64_t w0, uint64_t w1);
typedef __attribute__((swiftcall)) ProbeSwiftData (*ProbeNSDataToDataFn)(void *nsData);
typedef void (*ProbeArrayDestroyFn)(void *begin, size_t count, const void *typeMeta);

@protocol MacIslandTestCornerRadii <NSObject>
- (CGFloat)topLeft;
- (CGFloat)topRight;
@end

static id displayConfigWithID(uint32_t displayID) {
    static Class subclass;
    if (!subclass) {
        Class base = NSClassFromString(@"FBSDisplayConfiguration");
        subclass = objc_allocateClassPair(base, "MacIslandTestDisplayConfiguration", 0);
        IMP identityIMP = imp_implementationWithBlock(^id(id self) {
            return objc_getAssociatedObject(self, @selector(identity));
        });
        class_addMethod(subclass, @selector(identity), identityIMP, "@16@0:8");
        IMP copyIMP = imp_implementationWithBlock(^id(id self, NSZone *__unused zone) {
            return self;
        });
        class_addMethod(subclass, @selector(copyWithZone:), copyIMP, "@24@0:8^{_NSZone=}16");
        objc_registerClassPair(subclass);
    }
    TestDisplayIdentity *identity = [TestDisplayIdentity new];
    identity.displayID = displayID;
    id config = class_createInstance(subclass, 0);
    objc_setAssociatedObject(config, @selector(identity), identity, OBJC_ASSOCIATION_RETAIN_NONATOMIC);
    return config;
}

static NSData *encodeJSON(NSDictionary *dict) {
    return [NSJSONSerialization dataWithJSONObject:dict options:NSJSONWritingSortedKeys error:NULL];
}

static NSDictionary *decodeJSON(NSData *data) {
    return [NSJSONSerialization JSONObjectWithData:data options:0 error:NULL];
}

int main(void) {
    @autoreleasepool {
        if (!dlopen("/System/Library/PrivateFrameworks/ElementRegistryFoundation.framework/ElementRegistryFoundation", RTLD_NOW) ||
            !dlopen("/System/Library/PrivateFrameworks/MenuBarClient.framework/MenuBarClient", RTLD_NOW) ||
            !dlopen("/System/Library/PrivateFrameworks/ActivityUIServices.framework/ActivityUIServices", RTLD_NOW) ||
            !dlopen("/System/Library/PrivateFrameworks/ReplicatorServices.framework/ReplicatorServices", RTLD_NOW)) {
            fprintf(stderr, "Required scene-extension private frameworks unavailable\n");
            return 1;
        }

        TestFakeScreen *notched = [TestFakeScreen new];
        notched.frame = NSMakeRect(0, 0, 1512, 982);
        notched.safeAreaInsets = NSEdgeInsetsMake(32, 0, 0, 0);
        notched.auxLeft = [NSValue valueWithRect:NSMakeRect(0, 950, 666, 32)];
        notched.auxRight = [NSValue valueWithRect:NSMakeRect(846, 950, 666, 32)];
        notched.deviceDescription = @{@"NSScreenNumber": @101};

        TestFakeScreen *external = [TestFakeScreen new];
        external.frame = NSMakeRect(1512, 0, 2560, 1440);
        external.safeAreaInsets = NSEdgeInsetsMake(0, 0, 0, 0);
        external.deviceDescription = @{@"NSScreenNumber": @202};

        fakeScreens = @[notched, external];
        Method realScreens = class_getClassMethod(NSScreen.class, @selector(screens));
        Method mockScreens = class_getClassMethod(NSScreen.class, @selector(mi_testScreens));
        method_exchangeImplementations(realScreens, mockScreens);

        if (!MacIslandInstallSceneSettingsHooksForTesting()) {
            fprintf(stderr, "failed to install scene settings hooks\n");
            return 1;
        }

        Class mutableClass = NSClassFromString(@"FBSMutableSceneSettings");
        NSData *nativeMargins = encodeJSON(@{
            @"top": @12, @"leading": @8, @"bottom": @12, @"trailing": @8
        });
        NSValue *nativeMin = [NSValue valueWithSize:NSMakeSize(260, 32)];
        NSValue *nativeMax = [NSValue valueWithSize:NSMakeSize(260, 94)];
        NSValue *nativeSpace = [NSValue valueWithSize:NSMakeSize(454, 72)];
        NSValue *nativeObs = [NSValue valueWithRect:NSMakeRect(46, 0, 180, 32)];

        // 1. Apply notched B안 wing policy on built-in display 101 (stays at y=0, no short-host sentinel).
        NSObject<MacIslandTestSettings> *m1 = [mutableClass new];
        [m1 setClientIdentifier:@"com.apple.ClockAngel"];
        [m1 setElementKindIdentifier:[@"\"timer\"" dataUsingEncoding:NSUTF8StringEncoding]];
        [m1 setIntegratedLayoutMode:@3];
        [m1 setDisplayConfiguration:displayConfigWithID(101)];
        [m1 setElementViewLayoutMargins:nativeMargins];
        [m1 setElementViewMinimumSize:nativeMin];
        [m1 setElementViewMaximumSize:nativeMax];
        [m1 setIntegratedObstructionRectCoordinateSpace:nativeSpace];
        [m1 setIntegratedObstructionRect:nativeObs];

        NSRect publishedObs = [[m1 integratedObstructionRect] rectValue];
        if (MacIslandIsShortObstructionSentinel(publishedObs, 32) ||
            fabs(publishedObs.size.width - 182.0) > 0.001 ||
            fabs(publishedObs.size.height - 34.0) > 0.001) {
            fprintf(stderr, "expected canonical 182x34 obstruction in B안, got (%.1f, %.1f, %.1f, %.1f)\n",
                    publishedObs.origin.x, publishedObs.origin.y, publishedObs.size.width, publishedObs.size.height);
            return 1;
        }
        id<MacIslandTestCornerRadii> corners = [m1 integratedObstructionCornerRadii];
        if (!corners || fabs([corners topLeft]) > 0.001 || fabs([corners topRight]) > 0.001) {
            fprintf(stderr, "expected rectangular 0-radius corners on notched display\n");
            return 1;
        }
        NSDictionary *patchedMargins = decodeJSON([m1 elementViewLayoutMargins]);
        if (fabs([patchedMargins[@"leading"] doubleValue] - 12.0) > 0.001 ||
            fabs([patchedMargins[@"trailing"] doubleValue] - 12.0) > 0.001 ||
            fabs([patchedMargins[@"top"] doubleValue] - 40.0) > 0.001) {
            fprintf(stderr, "expected B안 margins (top=40, leading=12, trailing=12), got %s\n",
                    patchedMargins.description.UTF8String);
            return 1;
        }
        NSSize patchedMin = [[m1 elementViewMinimumSize] sizeValue];
        NSSize patchedMax = [[m1 elementViewMaximumSize] sizeValue];
        if (fabs(patchedMin.width - 344.0) > 0.001 || fabs(patchedMax.width - 529.0) > 0.001) {
            fprintf(stderr, "expected B안 min.w=344 and exact max.w=529, got min=%.1f max=%.1f\n",
                    patchedMin.width, patchedMax.width);
            return 1;
        }

        // 2. Freeze via real FBSSceneSettings copy -> mutableCopy (wiping object-level associated state),
        // then move the scene to external display 202 and verify full restoration.
        NSObject *frozen = [m1 copy];
        NSObject<MacIslandTestSettings> *m2 = [frozen mutableCopy];
        [m2 setDisplayConfiguration:displayConfigWithID(202)];

        if (![[m2 elementViewLayoutMargins] isEqualToData:nativeMargins]) {
            fprintf(stderr, "failed to restore native margins after mutableCopy -> external display\n");
            return 1;
        }
        if (!NSEqualSizes([[m2 elementViewMinimumSize] sizeValue], nativeMin.sizeValue) ||
            !NSEqualSizes([[m2 elementViewMaximumSize] sizeValue], nativeMax.sizeValue)) {
            fprintf(stderr, "failed to restore native min/max sizes after mutableCopy\n");
            return 1;
        }
        if (!NSEqualRects([[m2 integratedObstructionRect] rectValue], nativeObs.rectValue)) {
            fprintf(stderr, "failed to restore native obstruction rect after mutableCopy\n");
            return 1;
        }
        if ([m2 integratedObstructionCornerRadii] != nil) {
            fprintf(stderr, "leaked rectangular corners after mutableCopy onto external display\n");
            return 1;
        }

        // 3. Explicit unknown displayID (e.g. disconnected/external ID 999) must not
        // fall back to the built-in notched display.
        id<MacIslandTestSettings> m3 = [mutableClass new];
        [m3 setDisplayConfiguration:displayConfigWithID(999)];
        [m3 setElementViewLayoutMargins:nativeMargins];
        [m3 setElementViewMinimumSize:nativeMin];
        [m3 setElementViewMaximumSize:nativeMax];
        [m3 setIntegratedObstructionRectCoordinateSpace:nativeSpace];
        [m3 setIntegratedObstructionRect:nativeObs];
        if (![[m3 elementViewLayoutMargins] isEqualToData:nativeMargins] ||
            [m3 integratedObstructionCornerRadii] != nil) {
            fprintf(stderr, "unknown explicit displayID unexpectedly applied notched policy\n");
            return 1;
        }

        // 4. Verify non-finite maximum sizes serialize safely when audit telemetry is enabled.
        id<MacIslandTestSettings> m4 = [mutableClass new];
        [m4 setClientIdentifier:@"com.apple.MediaRemoteUIService"];
        [m4 setIntegratedLayoutMode:@2];
        [m4 setDisplayConfiguration:displayConfigWithID(101)];
        [m4 setElementViewLayoutMargins:nativeMargins];
        [m4 setElementViewMinimumSize:[NSValue valueWithSize:NSMakeSize(28, 28)]];
        [m4 setElementViewMaximumSize:[NSValue valueWithSize:NSMakeSize(INFINITY, 38)]];

        // 5. Detached minimal/mitosis scene (noObstruction) must remain 100% unpatched
        // both when Location is set before layout/obstruction and when set afterward.
        NSData *detachedMargins = encodeJSON(@{
            @"top": @3, @"leading": @3, @"bottom": @3, @"trailing": @3
        });
        NSData *noObstructionLoc = encodeJSON(@{@"noObstruction": @{}});
        NSValue *detachedMin = [NSValue valueWithSize:NSMakeSize(0, 32)];
        NSValue *detachedMax = [NSValue valueWithSize:NSMakeSize(45, 32)];
        NSValue *stalePillObs = [NSValue valueWithRect:NSMakeRect(0, 0, 180, 32)];

        id<MacIslandTestSettings> m5 = [mutableClass new];
        [m5 setClientIdentifier:@"com.apple.MediaRemoteUIService"];
        [m5 setIntegratedLayoutMode:@1];
        [m5 setDisplayConfiguration:displayConfigWithID(101)];
        [m5 setIntegratedObstructionLocation:noObstructionLoc];
        [m5 setElementViewLayoutMargins:detachedMargins];
        [m5 setElementViewMinimumSize:detachedMin];
        [m5 setElementViewMaximumSize:detachedMax];
        [m5 setIntegratedObstructionRect:stalePillObs];
        if (![[m5 elementViewLayoutMargins] isEqualToData:detachedMargins] ||
            !NSEqualSizes([[m5 elementViewMaximumSize] sizeValue], detachedMax.sizeValue) ||
            !NSEqualRects([[m5 integratedObstructionRect] rectValue], stalePillObs.rectValue) ||
            [m5 integratedObstructionCornerRadii] != nil) {
            fprintf(stderr, "detached noObstruction scene was unexpectedly patched\n");
            return 1;
        }

        id<MacIslandTestSettings> m6 = [mutableClass new];
        [m6 setDisplayConfiguration:displayConfigWithID(101)];
        [m6 setElementViewLayoutMargins:detachedMargins];
        [m6 setElementViewMinimumSize:detachedMin];
        [m6 setElementViewMaximumSize:detachedMax];
        [m6 setIntegratedObstructionRect:stalePillObs];
        [m6 setIntegratedObstructionLocation:noObstructionLoc];
        if (![[m6 elementViewLayoutMargins] isEqualToData:detachedMargins] ||
            !NSEqualSizes([[m6 elementViewMaximumSize] sizeValue], detachedMax.sizeValue) ||
            !NSEqualRects([[m6 integratedObstructionRect] rectValue], stalePillObs.rectValue) ||
            [m6 integratedObstructionCornerRadii] != nil) {
            fprintf(stderr, "late noObstruction location failed to restore native settings\n");
            return 1;
        }

        // 6. Compact leading & trailing wing scenes without obstructionSpace must get
        // steady 12/6 and 6/12 margins with zero transition jitter.
        NSData *compactLeadMargins = encodeJSON(@{
            @"top": @3, @"leading": @3, @"bottom": @3, @"trailing": @0
        });
        NSData *compactTrailMargins = encodeJSON(@{
            @"top": @3, @"leading": @0, @"bottom": @3, @"trailing": @3
        });
        NSValue *compactMin = [NSValue valueWithSize:NSMakeSize(0, 32)];
        NSValue *compactMax = [NSValue valueWithSize:NSMakeSize(112, 32)];

        id<MacIslandTestSettings> m7 = [mutableClass new];
        [m7 setClientIdentifier:@"com.apple.MediaRemoteUIService"];
        [m7 setIntegratedLayoutMode:@2];
        [m7 setDisplayConfiguration:displayConfigWithID(101)];
        [m7 setElementViewLayoutMargins:compactLeadMargins];
        [m7 setElementViewMinimumSize:compactMin];
        [m7 setElementViewMaximumSize:compactMax];
        [m7 setIntegratedObstructionRect:stalePillObs];
        NSDictionary *leadAfter = decodeJSON([m7 elementViewLayoutMargins]);
        if (fabs([leadAfter[@"leading"] doubleValue] - 12.0) > 0.001 ||
            fabs([leadAfter[@"trailing"] doubleValue] - 6.0) > 0.001 ||
            fabs([[m7 elementViewMaximumSize] sizeValue].width - 127.0) > 0.001) {
            fprintf(stderr, "compact leading jitter fix failed: margins=%s max=%.1f\n",
                    leadAfter.description.UTF8String, [[m7 elementViewMaximumSize] sizeValue].width);
            return 1;
        }

        id<MacIslandTestSettings> m8 = [mutableClass new];
        [m8 setClientIdentifier:@"com.apple.ClockAngel"];
        [m8 setIntegratedLayoutMode:@2];
        [m8 setDisplayConfiguration:displayConfigWithID(101)];
        [m8 setElementViewLayoutMargins:compactTrailMargins];
        [m8 setElementViewMinimumSize:compactMin];
        [m8 setElementViewMaximumSize:compactMax];
        [m8 setIntegratedObstructionRect:stalePillObs];
        NSDictionary *trailAfter = decodeJSON([m8 elementViewLayoutMargins]);
        if (fabs([trailAfter[@"leading"] doubleValue] - 6.0) > 0.001 ||
            fabs([trailAfter[@"trailing"] doubleValue] - 12.0) > 0.001 ||
            fabs([[m8 elementViewMaximumSize] sizeValue].width - 127.0) > 0.001) {
            fprintf(stderr, "compact trailing jitter fix failed: margins=%s max=%.1f\n",
                    trailAfter.description.UTF8String, [[m8 elementViewMaximumSize] sizeValue].width);
            return 1;
        }

        // 7. Hosted system banners (Volume / Brightness, family 1) must keep their snug native width.
        NSData *hostedMargins = encodeJSON(@{
            @"top": @8, @"leading": @11, @"bottom": @8, @"trailing": @11
        });
        id<MacIslandTestSettings> m9 = [mutableClass new];
        [m9 setClientIdentifier:@"com.apple.controlcenter"];
        [m9 setDisplayConfiguration:displayConfigWithID(101)];
        [m9 setHostedLayoutMargins:hostedMargins];
        [m9 setHostedMinimumSize:[NSValue valueWithSize:NSMakeSize(220, 32)]];
        [m9 setHostedMaximumSize:[NSValue valueWithSize:NSMakeSize(408, 982)]];
        [m9 setHostedIntegratedObstructionRectCoordinateSpace:[NSValue valueWithSize:NSMakeSize(309, 84)]];
        [m9 setHostedIntegratedObstructionRect:[NSValue valueWithRect:NSMakeRect(64.5, 0, 180, 32)]];
        if (fabs([[m9 hostedMinimumSize] sizeValue].width - 222.0) > 0.001) {
            fprintf(stderr, "hosted banner width unexpectedly inflated to %.1f\n",
                    [[m9 hostedMinimumSize] sizeValue].width);
            return 1;
        }

        // 8. General Live Activities (ActivityUIServices ElementActivitySceneExtension + ActivitySceneExtension):
        // rewrite remote/3rd-party 374pt @ 0.80x metrics to full notched wing width (430pt @ 1.0x around 182x34
        // canonical obstruction), preserve compact/minimal archive hash parity, avoid +extraY height inflation,
        // and restore original OPACK bytes after mutableCopy onto external display 202.
        ProbeMetaFn coderMetaFn = (ProbeMetaFn)dlsym(RTLD_DEFAULT, "$s18ReplicatorServices0A5CoderCMa");
        ProbeMetaFn reqMetaFn = (ProbeMetaFn)dlsym(RTLD_DEFAULT, "$s18ActivityUIServices0A14MetricsRequestCMa");
        ProbeMetaFn dataMetaFn = (ProbeMetaFn)dlsym(RTLD_DEFAULT, "$s10Foundation4DataVMa");
        ProbeEncodeFn encodeFn = (ProbeEncodeFn)dlsym(
            RTLD_DEFAULT, "$s18ReplicatorServices0A5CoderC20encodeNSSecureCodingy10Foundation4DataVSo0eF0_So8NSObjectpKFZ");
        ProbeDecodeFn decodeFn = (ProbeDecodeFn)dlsym(
            RTLD_DEFAULT, "$s18ReplicatorServices0A5CoderC20decodeNSSecureCoding_4fromxxm_10Foundation4DataVtKSo0eF0RzlFZ");
        ProbeDataToNSDataFn toNSData = (ProbeDataToNSDataFn)dlsym(
            RTLD_DEFAULT, "$s10Foundation4DataV19_bridgeToObjectiveCSo6NSDataCyF");
        ProbeNSDataToDataFn fromNSData = (ProbeNSDataToDataFn)dlsym(
            RTLD_DEFAULT, "$s10Foundation4DataV36_unconditionallyBridgeFromObjectiveCyACSo6NSDataCSgFZ");
        void *swiftCore = dlopen("/usr/lib/swift/libswiftCore.dylib", RTLD_LAZY);
        ProbeArrayDestroyFn destroyData = (ProbeArrayDestroyFn)dlsym(swiftCore ?: RTLD_DEFAULT, "swift_arrayDestroy");
        if (!coderMetaFn || !reqMetaFn || !dataMetaFn || !encodeFn || !decodeFn || !toNSData || !fromNSData || !destroyData) {
            fprintf(stderr, "failed to resolve ReplicatorCoder symbols\n");
            return 1;
        }
        void *coderMeta = coderMetaFn(0).meta;
        void *reqMeta = reqMetaFn(0).meta;
        void *dataMeta = dataMetaFn(0).meta;

        Class sizeDimCls = NSClassFromString(@"ActivityUIServices.SizeDimensionRequest");
        Class insetsCls = NSClassFromString(@"ActivityUIServices.ActivityEdgeInsets");
        Class itemCls = NSClassFromString(@"ActivityUIServices.ActivityItemMetricsRequest");
        Class saCls = NSClassFromString(@"ActivityUIServices.SystemApertureMetricsRequest");
        Class reqCls = NSClassFromString(@"ActivityUIServices.ActivityMetricsRequest");

        id<MacIslandTestSizeDim> expW = [(id<MacIslandTestSizeDim>)[sizeDimCls alloc] initWithMinimum:374.0 maximum:374.0 type:1];
        id<MacIslandTestSizeDim> expH = [(id<MacIslandTestSizeDim>)[sizeDimCls alloc] initWithMinimum:52.5 maximum:960.0 type:0];
        id<MacIslandTestEdgeInsets> expInsets = [(id<MacIslandTestEdgeInsets>)[insetsCls alloc] initWithTop:0 leading:20 bottom:0 trailing:20];
        id<MacIslandTestItemMetrics> expItem = [(id<MacIslandTestItemMetrics>)[itemCls alloc]
            initWithWidth:expW height:expH cornerRadius:32.0 edgeInsets:expInsets clipMargin:1.0 scaleFactor:0.80];

        id<MacIslandTestSizeDim> compW = [(id<MacIslandTestSizeDim>)[sizeDimCls alloc] initWithMinimum:0.0 maximum:37.0 type:0];
        id<MacIslandTestSizeDim> compH = [(id<MacIslandTestSizeDim>)[sizeDimCls alloc] initWithMinimum:37.0 maximum:37.0 type:1];
        id<MacIslandTestEdgeInsets> zeroInsets = [(id<MacIslandTestEdgeInsets>)[insetsCls alloc] initWithTop:0 leading:0 bottom:0 trailing:0];
        id<MacIslandTestItemMetrics> compItem = [(id<MacIslandTestItemMetrics>)[itemCls alloc]
            initWithWidth:compW height:compH cornerRadius:19.0 edgeInsets:zeroInsets clipMargin:1.0 scaleFactor:1.0];

        id<MacIslandTestSAMetrics> nativeSA = [(id<MacIslandTestSAMetrics>)[saCls alloc]
            initWithObstructionSize:CGSizeMake(227.5, 42.5)
               obstructionTopMargin:0.0
             expandedMetricsRequest:expItem
       compactLeadingMetricsRequest:compItem
      compactTrailingMetricsRequest:compItem
              minimalMetricsRequest:compItem];
        id<MacIslandTestItemMetrics> lockItem = [(id<MacIslandTestItemMetrics>)[itemCls alloc]
            initWithWidth:expW height:expH cornerRadius:24.0 edgeInsets:expInsets clipMargin:1.0 scaleFactor:0.80];
        id<MacIslandTestActivityMetrics> nativeActivityReq = [(id<MacIslandTestActivityMetrics>)[reqCls alloc]
            initWithLockScreenMetrics:lockItem systemApertureMetrics:nativeSA ambientMetrics:nil];

        void *swiftErr = NULL;
        ProbeSwiftData encNative = encodeFn((__bridge void *)nativeActivityReq, coderMeta, &swiftErr);
        if (swiftErr) { fprintf(stderr, "encode nativeActivityReq failed\n"); return 1; }
        NSData *bridgedNative = (__bridge_transfer NSData *)toNSData(encNative.w0, encNative.w1);
        destroyData(&encNative, 1, dataMeta);
        NSData *nativeMetricsData = [NSData dataWithData:bridgedNative];

        NSData *zeroMargins = encodeJSON(@{@"top": @0, @"leading": @0, @"bottom": @0, @"trailing": @0});
        NSObject<MacIslandTestSettings> *m10 = [mutableClass new];
        [m10 setClientIdentifier:@"com.apple.chrono.WidgetRenderer-Activities"];
        [m10 setIntegratedLayoutMode:@3];
        [m10 setDisplayConfiguration:displayConfigWithID(101)];
        [m10 setMetrics:nativeMetricsData];
        [m10 setElementViewLayoutMargins:zeroMargins];
        [m10 setElementViewMinimumSize:[NSValue valueWithSize:NSMakeSize(299.2, 34.0)]];
        [m10 setElementViewMaximumSize:[NSValue valueWithSize:NSMakeSize(299.2, 768.0)]];
        [m10 setIntegratedObstructionRect:[NSValue valueWithRect:NSMakeRect(59.6, 0, 180, 32)]];

        ProbeSwiftData decPatchedIn = fromNSData((__bridge void *)[m10 metrics]);
        swiftErr = NULL;
        void *rawDecodedPatched = decodeFn(reqMeta, decPatchedIn.w0, decPatchedIn.w1, reqMeta, coderMeta, &swiftErr);
        destroyData(&decPatchedIn, 1, dataMeta);
        if (swiftErr || !rawDecodedPatched) { fprintf(stderr, "decode patched metrics failed\n"); return 1; }
        id<MacIslandTestActivityMetrics> decodedPatched = (__bridge_transfer id<MacIslandTestActivityMetrics>)rawDecodedPatched;
        id<MacIslandTestSAMetrics> patchedSA = [decodedPatched systemApertureMetrics];
        id<MacIslandTestItemMetrics> patchedExp = [patchedSA expandedMetricsRequest];
        if (fabs([patchedSA obstructionSize].width - 182.0) > 0.001 ||
            fabs([patchedSA obstructionSize].height - 34.0) > 0.001 ||
            fabs([[patchedExp widthRequest] minimum] - 430.0) > 0.001 ||
            fabs([[patchedExp widthRequest] maximum] - 430.0) > 0.001 ||
            fabs([patchedExp scaleFactor] - 1.0) > 0.001 ||
            fabs([patchedExp cornerRadius] - 25.6) > 0.001 ||
            fabs([[patchedExp heightRequest] minimum] - 42.0) > 0.001) {
            fprintf(stderr, "unexpected patched Live Activity metrics: obs=(%.1f,%.1f) w=%.1f..%.1f s=%.2f cr=%.1f minH=%.1f\n",
                    [patchedSA obstructionSize].width, [patchedSA obstructionSize].height,
                    [[patchedExp widthRequest] minimum], [[patchedExp widthRequest] maximum],
                    [patchedExp scaleFactor], [patchedExp cornerRadius], [[patchedExp heightRequest] minimum]);
            return 1;
        }
        NSSize laMin = [[m10 elementViewMinimumSize] sizeValue];
        NSSize laMax = [[m10 elementViewMaximumSize] sizeValue];
        if (fabs(laMin.width - 430.0) > 0.001 || fabs(laMin.height - 42.0) > 0.001 ||
            fabs(laMax.width - 529.0) > 0.001 || fabs(laMax.height - 960.0) > 0.001) {
            fprintf(stderr, "unexpected Live Activity scene min/max: min=(%.1f,%.1f) max=(%.1f,%.1f)\n",
                    laMin.width, laMin.height, laMax.width, laMax.height);
            return 1;
        }

        NSObject *frozen10 = [m10 copy];
        id<MacIslandTestSettings> m11 = [frozen10 mutableCopy];
        [m11 setDisplayConfiguration:displayConfigWithID(202)];
        if (![[m11 metrics] isEqualToData:nativeMetricsData] ||
            fabs([[m11 elementViewMinimumSize] sizeValue].width - 299.2) > 0.001) {
            fprintf(stderr, "failed to restore native Live Activity metrics after mutableCopy -> external display\n");
            return 1;
        }

        // Detached minimal Live Activity keeps unpatched elementView margins/sizes while sharing
        // the notched ActivityMetricsRequest hash with compact/expanded scenes.
        id<MacIslandTestSettings> m12 = [mutableClass new];
        [m12 setClientIdentifier:@"com.apple.chrono.WidgetRenderer-Activities"];
        [m12 setIntegratedLayoutMode:@1];
        [m12 setDisplayConfiguration:displayConfigWithID(101)];
        [m12 setIntegratedObstructionLocation:noObstructionLoc];
        [m12 setMetrics:nativeMetricsData];
        [m12 setElementViewLayoutMargins:detachedMargins];
        [m12 setElementViewMinimumSize:detachedMin];
        [m12 setElementViewMaximumSize:detachedMax];
        [m12 setIntegratedObstructionRect:stalePillObs];
        if (![[m12 elementViewLayoutMargins] isEqualToData:detachedMargins] ||
            !NSEqualSizes([[m12 elementViewMaximumSize] sizeValue], detachedMax.sizeValue) ||
            [[m12 metrics] isEqualToData:nativeMetricsData]) {
            fprintf(stderr, "detached minimal Live Activity failed archive-hash parity or margin preservation\n");
            return 1;
        }

        // Direct setMetricsRequest: object hook must neither mutate caller's native object nor leak onto external display.
        NSObject<MacIslandTestSettings> *m13 = [mutableClass new];
        [m13 setDisplayConfiguration:displayConfigWithID(101)];
        [m13 setMetricsRequest:nativeActivityReq];
        id<MacIslandTestActivityMetrics> patchedObjReq = [m13 metricsRequest];
        if (fabs([[[nativeActivityReq systemApertureMetrics] expandedMetricsRequest] scaleFactor] - 0.80) > 0.001 ||
            fabs([[[patchedObjReq systemApertureMetrics] expandedMetricsRequest] scaleFactor] - 1.0) > 0.001) {
            fprintf(stderr, "setMetricsRequest: failed or mutated native request\n");
            return 1;
        }
        NSObject *frozen13 = [m13 copy];
        id<MacIslandTestSettings> m14 = [frozen13 mutableCopy];
        [m14 setDisplayConfiguration:displayConfigWithID(202)];
        if (![[m14 metricsRequest] isEqual:nativeActivityReq]) {
            fprintf(stderr, "setMetricsRequest: failed to restore native request on external display\n");
            return 1;
        }

        // 9. Verify 220pt notch (1800x1169) width alignment + volatile HostedSceneMetricsMaximumContentWidth
        // registration, KVO propagation to MenuBarAgent's suite NSUserDefaults, idempotence, and zero-disk cleanup.
        TestFakeScreen *notched220 = [TestFakeScreen new];
        notched220.frame = NSMakeRect(0, 0, 1800, 1169);
        notched220.safeAreaInsets = NSEdgeInsetsMake(38, 0, 0, 0);
        notched220.auxLeft = [NSValue valueWithRect:NSMakeRect(0, 1131, 790, 38)];
        notched220.auxRight = [NSValue valueWithRect:NSMakeRect(1010, 1131, 790, 38)];
        notched220.deviceDescription = @{@"NSScreenNumber": @303};
        fakeScreens = @[notched, external];

        NSString *tempContainerPath = [NSTemporaryDirectory() stringByAppendingPathComponent:NSUUID.UUID.UUIDString];
        [NSFileManager.defaultManager createDirectoryAtPath:[tempContainerPath stringByAppendingPathComponent:@"Library/Preferences"]
                                withIntermediateDirectories:YES
                                                 attributes:nil
                                                      error:NULL];
        NSString *suiteName = [NSString stringWithFormat:@"com.macisland.probe.%@", NSUUID.UUID.UUIDString];
        NSUserDefaults *suiteDefaults = [(id<MacIslandSuiteDefaultsInit>)[NSUserDefaults alloc]
            _initWithSuiteName:suiteName
                     container:[NSURL fileURLWithPath:tempContainerPath isDirectory:YES]];
        TestDefaultsObserver *kvo = [TestDefaultsObserver new];
        [suiteDefaults addObserver:kvo
                        forKeyPath:MacIslandHostedMaxContentWidthKey
                           options:NSKeyValueObservingOptionNew
                           context:NULL];

        NSUserDefaults *stdDefaults = NSUserDefaults.standardUserDefaults;
        [stdDefaults registerDefaults:@{@"MacIslandProbeUnrelatedKey": @42}];

        // 180pt notch -> 529pt
        MacIslandSyncHostedSceneMaximumContentWidthForTesting(stdDefaults);
        if (kvo.changeCount != 1 || fabs([suiteDefaults doubleForKey:MacIslandHostedMaxContentWidthKey] - 529.0) > 0.001) {
            fprintf(stderr, "expected KVO=1 and maxContentWidth=529.0 on 180pt notch, got KVO=%lu val=%.1f\n",
                    (unsigned long)kvo.changeCount, [suiteDefaults doubleForKey:MacIslandHostedMaxContentWidthKey]);
            return 1;
        }
        // Idempotent re-sync must not re-fire KVO
        MacIslandSyncHostedSceneMaximumContentWidthForTesting(stdDefaults);
        if (kvo.changeCount != 1) {
            fprintf(stderr, "redundant KVO fired on unchanged screen parameters (%lu)\n", (unsigned long)kvo.changeCount);
            return 1;
        }

        // 220pt notch -> 569pt, matching ClockAngel (522pt <= 569pt), Live Activities (470pt <= 569pt), and wide banners
        fakeScreens = @[notched, notched220, external];
        MacIslandSyncHostedSceneMaximumContentWidthForTesting(stdDefaults);
        if (kvo.changeCount != 2 || fabs([suiteDefaults doubleForKey:MacIslandHostedMaxContentWidthKey] - 569.0) > 0.001) {
            fprintf(stderr, "expected KVO=2 and maxContentWidth=569.0 on 220pt notch, got KVO=%lu val=%.1f\n",
                    (unsigned long)kvo.changeCount, [suiteDefaults doubleForKey:MacIslandHostedMaxContentWidthKey]);
            return 1;
        }

        NSObject<MacIslandTestSettings> *m15 = [mutableClass new];
        [m15 setClientIdentifier:@"com.apple.chrono.WidgetRenderer-Activities"];
        [m15 setIntegratedLayoutMode:@3];
        [m15 setDisplayConfiguration:displayConfigWithID(303)];
        [m15 setMetrics:nativeMetricsData];
        [m15 setElementViewLayoutMargins:zeroMargins];
        [m15 setElementViewMinimumSize:[NSValue valueWithSize:NSMakeSize(299.2, 34.0)]];
        [m15 setElementViewMaximumSize:[NSValue valueWithSize:NSMakeSize(569.0, 768.0)]];
        [m15 setIntegratedObstructionRect:[NSValue valueWithRect:NSMakeRect(59.6, 0, 220, 38)]];
        NSSize la220Min = [[m15 elementViewMinimumSize] sizeValue];
        NSSize la220Max = [[m15 elementViewMaximumSize] sizeValue];
        if (fabs(la220Min.width - 470.0) > 0.001 || fabs(la220Max.width - 569.0) > 0.001) {
            fprintf(stderr, "expected 220pt Live Activity min=470 max=569, got min=%.1f max=%.1f\n",
                    la220Min.width, la220Max.width);
            return 1;
        }

        // AirDropUI (com.apple.Sharing.AirDropUI / AirDropActivityAttributes) on 220x38 notch:
        // snug 274pt card floor (no 384pt dead black wings), 569pt ceiling for horizontal progress,
        // +16pt published obstruction clearance (56pt total -> content at 47pt, 9pt clear of 38pt notch),
        // late identifier hook re-evaluation, compact return to 40pt, and external-display restoration.
        NSData *airdropMargins = encodeJSON(@{
            @"top": @12, @"leading": @25, @"bottom": @25, @"trailing": @25
        });
        NSValue *airdropMin = [NSValue valueWithSize:NSMakeSize(222, 38)];
        NSValue *airdropMax = [NSValue valueWithSize:NSMakeSize(410, 1169)];
        NSValue *airdropSpace = [NSValue valueWithSize:NSMakeSize(274, 194)];
        NSValue *airdropObs = [NSValue valueWithRect:NSMakeRect(27, 0, 220, 38)];

        NSObject<MacIslandTestSettings> *m16 = [mutableClass new];
        [m16 setClientIdentifier:@"com.apple.Sharing.AirDropUI"];
        [m16 setElementKindIdentifier:[@"\"AirDropActivityAttributes\"" dataUsingEncoding:NSUTF8StringEncoding]];
        [m16 setIntegratedLayoutMode:@3];
        [m16 setDisplayConfiguration:displayConfigWithID(303)];
        [m16 setElementViewLayoutMargins:airdropMargins];
        [m16 setElementViewMinimumSize:airdropMin];
        [m16 setElementViewMaximumSize:airdropMax];
        [m16 setIntegratedObstructionRectCoordinateSpace:airdropSpace];
        [m16 setIntegratedObstructionRect:airdropObs];

        NSSize adMin = [[m16 elementViewMinimumSize] sizeValue];
        NSSize adMax = [[m16 elementViewMaximumSize] sizeValue];
        NSRect adObs = [[m16 integratedObstructionRect] rectValue];
        id<MacIslandTestCornerRadii> adCorners = [m16 integratedObstructionCornerRadii];
        if (fabs(adMin.width - 274.0) > 0.001 || fabs(adMin.height - 64.0) > 0.001 ||
            fabs(adMax.width - 569.0) > 0.001 ||
            fabs(adObs.origin.x - 26.0) > 0.001 || fabs(adObs.size.width - 222.0) > 0.001 ||
            fabs(adObs.size.height - 56.0) > 0.001 ||
            !adCorners || fabs([adCorners topLeft]) > 0.001) {
            fprintf(stderr, "unexpected AirDrop 220pt scene geometry: min=(%.1f,%.1f) max=(%.1f,%.1f) obs=(%.1f,%.1f,%.1f,%.1f)\n",
                    adMin.width, adMin.height, adMax.width, adMax.height,
                    adObs.origin.x, adObs.origin.y, adObs.size.width, adObs.size.height);
            return 1;
        }

        // AirDropUI Live Activity with ActivityMetricsRequest (real macOS sends metrics on
        // AirDropActivityAttributes scenes): airDropScene must take precedence over generic
        // activitySummary.present so width stays at 274pt instead of inflating to 384pt.
        NSObject<MacIslandTestSettings> *m16Metrics = [mutableClass new];
        [m16Metrics setClientIdentifier:@"com.apple.Sharing.AirDropUI"];
        [m16Metrics setElementKindIdentifier:[@"\"AirDropActivityAttributes\"" dataUsingEncoding:NSUTF8StringEncoding]];
        [m16Metrics setIntegratedLayoutMode:@3];
        [m16Metrics setDisplayConfiguration:displayConfigWithID(303)];
        [m16Metrics setMetrics:nativeMetricsData];
        [m16Metrics setElementViewLayoutMargins:airdropMargins];
        [m16Metrics setElementViewMinimumSize:airdropMin];
        [m16Metrics setElementViewMaximumSize:airdropMax];
        [m16Metrics setIntegratedObstructionRectCoordinateSpace:airdropSpace];
        [m16Metrics setIntegratedObstructionRect:airdropObs];
        NSSize adMetMin = [[m16Metrics elementViewMinimumSize] sizeValue];
        NSSize adMetMax = [[m16Metrics elementViewMaximumSize] sizeValue];
        NSRect adMetObs = [[m16Metrics integratedObstructionRect] rectValue];
        if (fabs(adMetMin.width - 274.0) > 0.001 || fabs(adMetMin.height - 64.0) > 0.001 ||
            fabs(adMetMax.width - 569.0) > 0.001 ||
            fabs(adMetObs.size.height - 56.0) > 0.001) {
            fprintf(stderr, "AirDrop scene with ActivityMetricsRequest got wrong geometry: min=(%.1f,%.1f) max=(%.1f,%.1f) obsH=%.1f\n",
                    adMetMin.width, adMetMin.height, adMetMax.width, adMetMax.height, adMetObs.size.height);
            return 1;
        }

        // Late elementKindIdentifier / clientIdentifier assignment after geometry is already set:
        NSObject<MacIslandTestSettings> *m17 = [mutableClass new];
        [m17 setDisplayConfiguration:displayConfigWithID(303)];
        [m17 setElementViewLayoutMargins:airdropMargins];
        [m17 setElementViewMinimumSize:airdropMin];
        [m17 setElementViewMaximumSize:airdropMax];
        [m17 setIntegratedObstructionRectCoordinateSpace:airdropSpace];
        [m17 setIntegratedObstructionRect:airdropObs];
        if (fabs([[m17 elementViewMinimumSize] sizeValue].width - 384.0) > 0.001 ||
            fabs([[m17 integratedObstructionRect] rectValue].size.height - 40.0) > 0.001) {
            fprintf(stderr, "expected generic 384pt/40pt geometry before AirDrop identifier arrives\n");
            return 1;
        }
        [m17 setElementKindIdentifier:[@"\"AirDropActivityAttributes\"" dataUsingEncoding:NSUTF8StringEncoding]];
        if (fabs([[m17 elementViewMinimumSize] sizeValue].width - 274.0) > 0.001 ||
            fabs([[m17 integratedObstructionRect] rectValue].size.height - 56.0) > 0.001) {
            fprintf(stderr, "late setElementKindIdentifier: failed to switch scene to AirDrop card geometry\n");
            return 1;
        }

        // Compact transition after mutableCopy returns obstruction height to canonical 40pt:
        NSObject *frozen16 = [m16 copy];
        NSObject<MacIslandTestSettings> *m18 = [frozen16 mutableCopy];
        [m18 setIntegratedLayoutMode:@2];
        [m18 setElementViewMaximumSize:[NSValue valueWithSize:NSMakeSize(127, 38)]];
        [m18 setIntegratedObstructionRectCoordinateSpace:[NSValue valueWithSize:NSMakeSize(127, 38)]];
        if (fabs([[m18 integratedObstructionRect] rectValue].size.height - 40.0) > 0.001) {
            fprintf(stderr, "compact AirDrop wing failed to restore canonical 40pt obstruction height\n");
            return 1;
        }

        // ControlCenter battery banners (hosted family=1):
        // charging (220x50 -> 382pt) and low-battery warning (300x60 -> 462pt) widen on
        // the 220pt notch, restore stock widths on external display, and leave 309x60
        // Volume/Brightness HUD untouched.
        NSData *ccMargins = encodeJSON(@{@"top": @44, @"leading": @16, @"bottom": @16, @"trailing": @16});
        NSObject<MacIslandTestSettings> *ccCharge = [mutableClass new];
        [ccCharge setClientIdentifier:@"com.apple.controlcenter"];
        [ccCharge setDisplayConfiguration:displayConfigWithID(303)];
        [ccCharge setHostedLayoutMargins:ccMargins];
        [ccCharge setHostedMinimumSize:[NSValue valueWithSize:NSMakeSize(220, 50)]];
        [ccCharge setHostedMaximumSize:[NSValue valueWithSize:NSMakeSize(220, 50)]];
        [ccCharge setHostedIntegratedObstructionRect:[NSValue valueWithRect:NSMakeRect(0, 0, 220, 38)]];
        if (fabs([[ccCharge hostedMinimumSize] sizeValue].width - 382.0) > 0.001 ||
            fabs([[ccCharge hostedMaximumSize] sizeValue].width - 569.0) > 0.001) {
            fprintf(stderr, "expected ControlCenter charging banner 382..569 on 220pt notch, got %.1f..%.1f\n",
                    [[ccCharge hostedMinimumSize] sizeValue].width,
                    [[ccCharge hostedMaximumSize] sizeValue].width);
            return 1;
        }
        NSObject<MacIslandTestSettings> *ccChargeExt = [[ccCharge copy] mutableCopy];
        [ccChargeExt setDisplayConfiguration:displayConfigWithID(202)];
        if (!NSEqualSizes([[ccChargeExt hostedMinimumSize] sizeValue], NSMakeSize(220, 50)) ||
            !NSEqualSizes([[ccChargeExt hostedMaximumSize] sizeValue], NSMakeSize(220, 50))) {
            fprintf(stderr, "ControlCenter charging banner did not restore 220x50 on external display\n");
            return 1;
        }

        NSObject<MacIslandTestSettings> *ccWarn = [mutableClass new];
        [ccWarn setClientIdentifier:@"com.apple.controlcenter"];
        [ccWarn setDisplayConfiguration:displayConfigWithID(303)];
        [ccWarn setHostedLayoutMargins:ccMargins];
        [ccWarn setHostedMinimumSize:[NSValue valueWithSize:NSMakeSize(300, 60)]];
        [ccWarn setHostedMaximumSize:[NSValue valueWithSize:NSMakeSize(300, 60)]];
        [ccWarn setHostedIntegratedObstructionRect:[NSValue valueWithRect:NSMakeRect(40, 0, 220, 38)]];
        if (fabs([[ccWarn hostedMinimumSize] sizeValue].width - 462.0) > 0.001 ||
            fabs([[ccWarn hostedMaximumSize] sizeValue].width - 569.0) > 0.001) {
            fprintf(stderr, "expected ControlCenter warning banner 462..569 on 220pt notch, got %.1f..%.1f\n",
                    [[ccWarn hostedMinimumSize] sizeValue].width,
                    [[ccWarn hostedMaximumSize] sizeValue].width);
            return 1;
        }

        NSObject<MacIslandTestSettings> *ccVolume = [mutableClass new];
        [ccVolume setClientIdentifier:@"com.apple.controlcenter"];
        [ccVolume setDisplayConfiguration:displayConfigWithID(303)];
        [ccVolume setHostedLayoutMargins:ccMargins];
        [ccVolume setHostedMinimumSize:[NSValue valueWithSize:NSMakeSize(309, 60)]];
        [ccVolume setHostedMaximumSize:[NSValue valueWithSize:NSMakeSize(309, 60)]];
        [ccVolume setHostedIntegratedObstructionRect:[NSValue valueWithRect:NSMakeRect(44.5, 0, 220, 38)]];
        if (fabs([[ccVolume hostedMinimumSize] sizeValue].width - 309.0) > 0.001 ||
            fabs([[ccVolume hostedMaximumSize] sizeValue].width - 309.0) > 0.001) {
            fprintf(stderr, "ControlCenter volume HUD 309x60 must stay 309pt, got %.1f..%.1f\n",
                    [[ccVolume hostedMinimumSize] sizeValue].width,
                    [[ccVolume hostedMaximumSize] sizeValue].width);
            return 1;
        }

        // Screen Recording (com.apple.screencaptureui / ScreenRecordingActivityAttributes) on 220x38 notch:
        // widens to 420pt (220 + 200) without extraY height inflation so timer and StopButton flank the notch cleanly,
        // supports late identifier arrival, stays compact in layoutMode=2, and restores 260x60 on external displays.
        NSData *srMargins = encodeJSON(@{@"top": @12, @"leading": @12, @"bottom": @12, @"trailing": @12});
        NSValue *srMinValue = [NSValue valueWithSize:NSMakeSize(260, 60)];
        NSValue *srMaxValue = [NSValue valueWithSize:NSMakeSize(408, 768)];
        NSValue *srSpace = [NSValue valueWithSize:NSMakeSize(420, 60)];
        NSValue *srObs = [NSValue valueWithRect:NSMakeRect(20, 0, 220, 38)];

        NSObject<MacIslandTestSettings> *sr220 = [mutableClass new];
        [sr220 setClientIdentifier:@"com.apple.screencaptureui"];
        [sr220 setElementKindIdentifier:[@"\"ScreenRecordingActivityAttributes\"" dataUsingEncoding:NSUTF8StringEncoding]];
        [sr220 setIntegratedLayoutMode:@3];
        [sr220 setDisplayConfiguration:displayConfigWithID(303)];
        [sr220 setElementViewLayoutMargins:srMargins];
        [sr220 setElementViewMinimumSize:srMinValue];
        [sr220 setElementViewMaximumSize:srMaxValue];
        [sr220 setIntegratedObstructionRectCoordinateSpace:srSpace];
        [sr220 setIntegratedObstructionRect:srObs];
        NSSize srPatchedMin = [[sr220 elementViewMinimumSize] sizeValue];
        NSSize srPatchedMax = [[sr220 elementViewMaximumSize] sizeValue];
        if (fabs(srPatchedMin.width - 420.0) > 0.001 || fabs(srPatchedMin.height - 60.0) > 0.001 ||
            fabs(srPatchedMax.width - 569.0) > 0.001) {
            fprintf(stderr, "unexpected ScreenRecording 220pt geometry: min=(%.1f,%.1f) max=(%.1f,%.1f)\n",
                    srPatchedMin.width, srPatchedMin.height, srPatchedMax.width, srPatchedMax.height);
            return 1;
        }

        NSObject<MacIslandTestSettings> *srMetrics = [mutableClass new];
        [srMetrics setClientIdentifier:@"com.apple.screencaptureui"];
        [srMetrics setElementKindIdentifier:[@"\"ScreenRecordingActivityAttributes\"" dataUsingEncoding:NSUTF8StringEncoding]];
        [srMetrics setIntegratedLayoutMode:@3];
        [srMetrics setDisplayConfiguration:displayConfigWithID(303)];
        [srMetrics setMetrics:nativeMetricsData];
        [srMetrics setElementViewLayoutMargins:srMargins];
        [srMetrics setElementViewMinimumSize:srMinValue];
        [srMetrics setElementViewMaximumSize:srMaxValue];
        [srMetrics setIntegratedObstructionRectCoordinateSpace:srSpace];
        [srMetrics setIntegratedObstructionRect:srObs];
        NSSize srMetMin = [[srMetrics elementViewMinimumSize] sizeValue];
        NSSize srMetMax = [[srMetrics elementViewMaximumSize] sizeValue];
        if (fabs(srMetMin.width - 420.0) > 0.001 || fabs(srMetMin.height - 60.0) > 0.001 ||
            fabs(srMetMax.width - 569.0) > 0.001) {
            fprintf(stderr, "ScreenRecording scene with ActivityMetricsRequest got wrong geometry: min=(%.1f,%.1f) max=(%.1f,%.1f)\n",
                    srMetMin.width, srMetMin.height, srMetMax.width, srMetMax.height);
            return 1;
        }

        NSObject<MacIslandTestSettings> *srLate = [mutableClass new];
        [srLate setIntegratedLayoutMode:@3];
        [srLate setDisplayConfiguration:displayConfigWithID(303)];
        [srLate setElementViewLayoutMargins:srMargins];
        [srLate setElementViewMinimumSize:srMinValue];
        [srLate setElementViewMaximumSize:srMaxValue];
        [srLate setIntegratedObstructionRectCoordinateSpace:srSpace];
        [srLate setIntegratedObstructionRect:srObs];
        if (fabs([[srLate elementViewMinimumSize] sizeValue].width - 384.0) > 0.001 ||
            fabs([[srLate elementViewMinimumSize] sizeValue].height - 94.0) > 0.001) {
            fprintf(stderr, "expected generic 384x94 geometry before ScreenRecording identifier arrives, got %.1fx%.1f\n",
                    [[srLate elementViewMinimumSize] sizeValue].width,
                    [[srLate elementViewMinimumSize] sizeValue].height);
            return 1;
        }
        [srLate setClientIdentifier:@"com.apple.screencaptureui"];
        [srLate setElementKindIdentifier:[@"\"ScreenRecordingActivityAttributes\"" dataUsingEncoding:NSUTF8StringEncoding]];
        if (fabs([[srLate elementViewMinimumSize] sizeValue].width - 420.0) > 0.001 ||
            fabs([[srLate elementViewMinimumSize] sizeValue].height - 60.0) > 0.001) {
            fprintf(stderr, "late ScreenRecording identifier failed to switch to 420x60, got %.1fx%.1f\n",
                    [[srLate elementViewMinimumSize] sizeValue].width,
                    [[srLate elementViewMinimumSize] sizeValue].height);
            return 1;
        }

        NSObject *frozenSR = [sr220 copy];
        NSObject<MacIslandTestSettings> *srCompact = [frozenSR mutableCopy];
        [srCompact setIntegratedLayoutMode:@2];
        [srCompact setElementViewMinimumSize:[NSValue valueWithSize:NSMakeSize(260, 38)]];
        [srCompact setElementViewMaximumSize:[NSValue valueWithSize:NSMakeSize(340, 38)]];
        [srCompact setIntegratedObstructionRectCoordinateSpace:[NSValue valueWithSize:NSMakeSize(340, 38)]];
        if (fabs([[srCompact elementViewMinimumSize] sizeValue].height - 38.0) > 0.001 ||
            fabs([[srCompact integratedObstructionRect] rectValue].size.height - 40.0) > 0.001) {
            fprintf(stderr, "compact ScreenRecording failed to keep compact 38/40 height\n");
            return 1;
        }

        NSObject<MacIslandTestSettings> *srExt = [frozenSR mutableCopy];
        [srExt setDisplayConfiguration:displayConfigWithID(202)];
        if (!NSEqualSizes([[srExt elementViewMinimumSize] sizeValue], srMinValue.sizeValue) ||
            !NSEqualSizes([[srExt elementViewMaximumSize] sizeValue], srMaxValue.sizeValue)) {
            fprintf(stderr, "ScreenRecording scene failed native restoration on external display\n");
            return 1;
        }

        // External display restoration after mutableCopy:
        NSObject<MacIslandTestSettings> *m19 = [frozen16 mutableCopy];
        [m19 setDisplayConfiguration:displayConfigWithID(202)];
        if (![[m19 elementViewLayoutMargins] isEqualToData:airdropMargins] ||
            !NSEqualSizes([[m19 elementViewMinimumSize] sizeValue], airdropMin.sizeValue) ||
            !NSEqualSizes([[m19 elementViewMaximumSize] sizeValue], airdropMax.sizeValue) ||
            !NSEqualRects([[m19 integratedObstructionRect] rectValue], airdropObs.rectValue) ||
            [m19 integratedObstructionCornerRadii] != nil) {
            fprintf(stderr, "AirDrop scene failed full native restoration on external display\n");
            return 1;
        }

        // Clamshell / external non-notched only -> passively wake suite KVO (408.0) without requiring a prior read,
        // strip registered key (nil), and keep unrelated registered keys intact.
        fakeScreens = @[external];
        MacIslandSyncHostedSceneMaximumContentWidthForTesting(stdDefaults);
        if (kvo.changeCount < 3 || fabs(kvo.lastObservedWidth - 408.0) > 0.001) {
            fprintf(stderr, "clamshell sync failed to wake passive suite KVO observer (KVO=%lu, last=%.1f)\n",
                    (unsigned long)kvo.changeCount, kvo.lastObservedWidth);
            return 1;
        }
        id afterClamshellObj = [suiteDefaults objectForKey:MacIslandHostedMaxContentWidthKey];
        if (afterClamshellObj != nil || [stdDefaults integerForKey:@"MacIslandProbeUnrelatedKey"] != 42) {
            fprintf(stderr, "failed clamshell HostedSceneMetricsMaximumContentWidth cleanup (obj=%s)\n",
                    [afterClamshellObj description].UTF8String ?: "nil");
            return 1;
        }
        // Idempotent clamshell re-sync must not re-fire KVO
        NSUInteger settledKVO = kvo.changeCount;
        MacIslandSyncHostedSceneMaximumContentWidthForTesting(stdDefaults);
        if (kvo.changeCount != settledKVO || [suiteDefaults objectForKey:MacIslandHostedMaxContentWidthKey] != nil) {
            fprintf(stderr, "redundant KVO fired on unchanged clamshell screens (%lu vs %lu)\n",
                    (unsigned long)kvo.changeCount, (unsigned long)settledKVO);
            return 1;
        }
        NSArray<NSString *> *writtenPlists = [NSFileManager.defaultManager
            contentsOfDirectoryAtPath:[tempContainerPath stringByAppendingPathComponent:@"Library/Preferences"]
                                error:NULL];
        if (writtenPlists.count != 0) {
            fprintf(stderr, "unexpected disk plist created during volatile NSRegistrationDomain sync: %s\n",
                    writtenPlists.description.UTF8String);
            return 1;
        }

        [suiteDefaults removeObserver:kvo forKeyPath:MacIslandHostedMaxContentWidthKey];
        [NSFileManager.defaultManager removeItemAtPath:tempContainerPath error:NULL];
        NSMutableDictionary *cleanReg = [[stdDefaults volatileDomainForName:NSRegistrationDomain] mutableCopy];
        [cleanReg removeObjectForKey:@"MacIslandProbeUnrelatedKey"];
        [stdDefaults removeVolatileDomainForName:NSRegistrationDomain];
        if (cleanReg.count > 0) [stdDefaults setVolatileDomain:cleanReg forName:NSRegistrationDomain];

        // 10. Scale matrix: 14"/16" MacBook Pro scaled modes. The camera housing is ~370x64 panel
        // pixels on both 254ppi panels, so the notch spans ~140pt (1147/1312 modes) to ~251pt
        // (14" 2056 mode). Every notch-relative layout must track the measured cutout width.
        struct { CGFloat w, h, notch, inset; } scaleModes[] = {
            {1147, 745, 140, 24}, {1352, 878, 165, 28}, {1496, 967, 160, 27}, {1512, 982, 185, 32},
            {1728, 1117, 185, 32}, {1800, 1169, 220, 38}, {2056, 1329, 220, 38}, {2056, 1329, 251, 43},
        };
        size_t scaleCount = sizeof(scaleModes) / sizeof(scaleModes[0]);
        for (size_t i = 0; i < scaleCount; i++) {
            CGFloat W = scaleModes[i].w, H = scaleModes[i].h, n = scaleModes[i].notch, h = scaleModes[i].inset;
            uint32_t displayID = 500 + (uint32_t)i;
            TestFakeScreen *scaled = [TestFakeScreen new];
            scaled.frame = NSMakeRect(0, 0, W, H);
            scaled.safeAreaInsets = NSEdgeInsetsMake(h, 0, 0, 0);
            scaled.auxLeft = [NSValue valueWithRect:NSMakeRect(0, H - h, (W - n) / 2, h)];
            scaled.auxRight = [NSValue valueWithRect:NSMakeRect((W + n) / 2, H - h, (W - n) / 2, h)];
            scaled.deviceDescription = @{@"NSScreenNumber": @(displayID)};
            fakeScreens = @[scaled, external];
            CGFloat expectedMax = MAX(n + MacIslandStockMaxWidthWingSpan, 408.0);
            if (fabs(MacIslandScreenExpandedMaxWidth((NSScreen *)scaled) - expectedMax) > 0.001) {
                fprintf(stderr, "scale %.0fpt notch @%.0f: expanded max %.1f != %.1f\n",
                        n, W, MacIslandScreenExpandedMaxWidth((NSScreen *)scaled), expectedMax);
                return 1;
            }

            // ClockAngel timer: floor tracks notch + 164, ceiling notch + 349, and the Clock
            // provider's canonical + 2 * 150pt wings must fit under that ceiling.
            NSObject<MacIslandTestSettings> *clock = [mutableClass new];
            [clock setClientIdentifier:@"com.apple.ClockAngel"];
            [clock setElementKindIdentifier:[@"\"timer\"" dataUsingEncoding:NSUTF8StringEncoding]];
            [clock setIntegratedLayoutMode:@3];
            [clock setDisplayConfiguration:displayConfigWithID(displayID)];
            [clock setElementViewLayoutMargins:nativeMargins];
            [clock setElementViewMinimumSize:[NSValue valueWithSize:NSMakeSize(260, h)]];
            [clock setElementViewMaximumSize:[NSValue valueWithSize:NSMakeSize(260, 94)]];
            [clock setIntegratedObstructionRectCoordinateSpace:nativeSpace];
            [clock setIntegratedObstructionRect:[NSValue valueWithRect:NSMakeRect((260 - n) / 2, 0, n, h)]];
            NSSize clockMin = [[clock elementViewMinimumSize] sizeValue];
            NSSize clockMax = [[clock elementViewMaximumSize] sizeValue];
            CGFloat clockCanonical = [[clock integratedObstructionRect] rectValue].size.width;
            if (fabs(clockMin.width - (n + 164)) > 0.001 || fabs(clockMax.width - expectedMax) > 0.001 ||
                clockCanonical + 2 * 150 > clockMax.width + 0.001) {
                fprintf(stderr, "scale %.0fpt notch @%.0f: clock min=%.1f max=%.1f canonical=%.1f\n",
                        n, W, clockMin.width, clockMax.width, clockCanonical);
                return 1;
            }

            // Screen Recording keeps 100pt per wing on every notch size.
            NSObject<MacIslandTestSettings> *sr = [mutableClass new];
            [sr setClientIdentifier:@"com.apple.screencaptureui"];
            [sr setElementKindIdentifier:[@"\"ScreenRecordingActivityAttributes\"" dataUsingEncoding:NSUTF8StringEncoding]];
            [sr setIntegratedLayoutMode:@3];
            [sr setDisplayConfiguration:displayConfigWithID(displayID)];
            [sr setElementViewLayoutMargins:srMargins];
            [sr setElementViewMinimumSize:srMinValue];
            [sr setElementViewMaximumSize:srMaxValue];
            [sr setIntegratedObstructionRectCoordinateSpace:srSpace];
            [sr setIntegratedObstructionRect:[NSValue valueWithRect:NSMakeRect((260 - n) / 2, 0, n, h)]];
            NSSize srMin = [[sr elementViewMinimumSize] sizeValue];
            if (fabs(srMin.width - (n + MacIslandScreenRecordingWingSpan)) > 0.001) {
                fprintf(stderr, "scale %.0fpt notch @%.0f: screen recording min=%.1f\n", n, W, srMin.width);
                return 1;
            }

            // ControlCenter battery banners keep Apple's fixed 220x50 / 300x60 stock sizes
            // (assumed notch-independent) and widen to notch + 162 / notch + 242; the 309pt
            // Volume/Brightness HUD stays untouched.
            struct { CGFloat w, h, expected; } banners[] = {
                {220, 50, MIN(n + 162, W)}, {300, 60, MIN(n + 242, W)}, {309, 60, 309},
            };
            for (size_t b = 0; b < 3; b++) {
                NSObject<MacIslandTestSettings> *cc = [mutableClass new];
                [cc setClientIdentifier:@"com.apple.controlcenter"];
                [cc setDisplayConfiguration:displayConfigWithID(displayID)];
                [cc setHostedLayoutMargins:ccMargins];
                [cc setHostedMinimumSize:[NSValue valueWithSize:NSMakeSize(banners[b].w, banners[b].h)]];
                [cc setHostedMaximumSize:[NSValue valueWithSize:NSMakeSize(banners[b].w, banners[b].h)]];
                [cc setHostedIntegratedObstructionRect:[NSValue valueWithRect:NSMakeRect((banners[b].w - n) / 2, 0, n, h)]];
                CGFloat got = [[cc hostedMinimumSize] sizeValue].width;
                if (fabs(got - banners[b].expected) > 0.001) {
                    fprintf(stderr, "scale %.0fpt notch @%.0f: banner %.0fx%.0f min=%.1f expected %.1f\n",
                            n, W, banners[b].w, banners[b].h, got, banners[b].expected);
                    return 1;
                }
            }
        }
        printf("scale_matrix=ok cases=%zu\n", scaleCount);

        printf("safearea=ok canonical=(%.1f,%.1f,%.0fx%.0f) activity_expanded=%.0f@%.1fx max_content_220=569 restored_corners=nil\n",
               publishedObs.origin.x, publishedObs.origin.y, publishedObs.size.width, publishedObs.size.height,
               [[patchedExp widthRequest] maximum], [patchedExp scaleFactor]);
        return 0;
    }
}
