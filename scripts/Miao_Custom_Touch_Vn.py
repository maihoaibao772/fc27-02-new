#!/usr/bin/env python3
"""
miao_custom_touch_vn.py — NX2Apple Custom Touch & Combo Mod (Việt hóa hoàn chỉnh)
Dựa trên NX2Apple_CustomTouchMod của mokaillustra (Discussion #1723):
  - Kéo thả & phóng to/thu nhỏ riêng từng nút ngay trong game (0.55x–1.8x), 40 bước Undo/Redo.
  - Tạo nút Custom Combo 1 chạm (đặt tên bất kỳ, gán nhiều phím Switch).
  - Ẩn/hiện từng nút, lưu nhiều Preset nút bấm, cần gạt trái tự do (Floating Stick).
  - Lưu 2 lớp (NSUserDefaults + Documents/touch-layouts/<TitleID>.txt), 0 UIWindow phụ (an toàn LiveContainer).
"""

import argparse
import pathlib
import shutil
import sys

DM_CUSTOM_TOUCH_INC_M = '// === DmCustomTouch.inc (Modular Touchscreen Customization & Combos) ===\nstatic NSString *const k_toggle_key = @"launcher.DM_TOUCH_TOGGLE";\nstatic NSString *const k_custom_buttons_key = @"launcher.DM_TOUCH_CUSTOM_BUTTONS";\nstatic NSString *const k_control_scales_key = @"launcher.DM_TOUCH_CONTROL_SCALES";\nstatic NSString *const k_control_visibility_key = @"launcher.DM_TOUCH_CONTROL_VISIBILITY";\nstatic NSString *const k_floating_stick_key = @"launcher.DM_TOUCH_FLOATING_STICK";\nstatic NSString *const k_swipe_look_key = @"launcher.DM_TOUCH_SWIPE_LOOK";\nstatic NSString *const k_look_sensitivity_key = @"launcher.DM_TOUCH_LOOK_SENSITIVITY";\nstatic NSString *const k_touch_presets_key = @"launcher.DM_TOUCH_PRESETS";\nstatic NSString *const k_active_touch_preset_key = @"launcher.DM_TOUCH_ACTIVE_PRESET";\nstatic NSString *gamePreferenceKey(NSString *base) {\n    const char *tid = dm_profile()->id;\n    NSString *title = (tid && *tid) ? [NSString stringWithUTF8String:tid] : @"unknown";\n    return [NSString stringWithFormat:@"%@.%@", base, title ?: @"unknown"];\n}\nstatic NSString *touchLayoutFilePath(void) {\n    NSString *title = [NSString stringWithUTF8String:dm_profile()->id ?: "unknown"] ?: @"unknown";\n    NSString *documents = NSSearchPathForDirectoriesInDomains(NSDocumentDirectory, NSUserDomainMask, YES).firstObject;\n    return [[documents stringByAppendingPathComponent:@"touch-layouts"] stringByAppendingPathComponent:[title stringByAppendingPathExtension:@"txt"]];\n}\nstatic NSString *readTouchLayoutFile(void) { return [NSString stringWithContentsOfFile:touchLayoutFilePath() encoding:NSUTF8StringEncoding error:nil]; }\nstatic BOOL writeTouchLayoutFile(NSString *value) {\n    NSString *path = touchLayoutFilePath(), *folder = [path stringByDeletingLastPathComponent]; NSError *error = nil;\n    if (![NSFileManager.defaultManager createDirectoryAtPath:folder withIntermediateDirectories:YES attributes:nil error:&error]) return NO;\n    if (![value writeToFile:path atomically:YES encoding:NSUTF8StringEncoding error:&error]) return NO;\n    return [[NSString stringWithContentsOfFile:path encoding:NSUTF8StringEncoding error:nil] isEqualToString:value];\n}\nstatic id savedGamePreference(NSString *base) {\n    NSUserDefaults *defaults = NSUserDefaults.standardUserDefaults; NSString *key = gamePreferenceKey(base);\n    id value = [defaults objectForKey:key];\n    if (!value) { value = [defaults objectForKey:base]; if (value) [defaults setObject:value forKey:key]; }\n    return value;\n}\nstatic UIButton *touchEditorButton(NSString *title, NSString *image) {\n    UIButtonConfiguration *c = UIButtonConfiguration.filledButtonConfiguration;\n    c.title = title; c.image = image.length ? [UIImage systemImageNamed:image] : nil;\n    c.cornerStyle = UIButtonConfigurationCornerStyleCapsule; c.buttonSize = UIButtonConfigurationSizeSmall;\n    c.baseBackgroundColor = [UIColor colorWithWhite:0.08 alpha:0.88]; c.baseForegroundColor = UIColor.whiteColor;\n    return [UIButton buttonWithConfiguration:c primaryAction:nil];\n}\nstatic void scaleGeoControl(DmPadGeo *g, int c, CGFloat scale) {\n    if (c == DM_PAD_C_FACE) {\n        g->faceGap *= scale; g->faceR *= scale; g->faceHitR *= scale;\n        for (int i = 0; i < 4; i++) { g->faceKey[i] = CGPointMake(g->face.x + (g->faceKey[i].x - g->face.x) * scale, g->face.y + (g->faceKey[i].y - g->face.y) * scale); g->faceKeyR[i] *= scale; g->faceKeyHitR[i] *= scale; }\n    } else if (c >= DM_PAD_C_A && c <= DM_PAD_C_Y) { int i = c - DM_PAD_C_A; g->faceKeyR[i] *= scale; g->faceKeyHitR[i] *= scale; }\n    else if (c == DM_PAD_C_STICK) { g->stickR *= scale; g->knobR *= scale; }\n    else if (c == DM_PAD_C_DPAD) { g->dpadR *= scale; g->armW *= scale; g->armIn *= scale; }\n    else if (c >= DM_PAD_C_ZL && c <= DM_PAD_C_R) g->dropR[c - DM_PAD_C_ZL] *= scale;\n    else if (c == DM_PAD_C_L3 || c == DM_PAD_C_R3) g->clickSize[c - DM_PAD_C_L3] *= scale;\n    else if (c == DM_PAD_C_MINUS || c == DM_PAD_C_PLUS) { CGRect *r = &g->pill[c - DM_PAD_C_MINUS]; CGPoint center = CGPointMake(CGRectGetMidX(*r), CGRectGetMidY(*r)); r->size.width *= scale; r->size.height *= scale; r->origin.x = center.x - r->size.width / 2; r->origin.y = center.y - r->size.height / 2; }\n}\n@implementation DmGamepad (CustomTouch)\n- (id<CAAction>)actionForLayer:(CALayer *)layer forKey:(NSString *)event { return (id<CAAction>)NSNull.null; }\n- (void)customTouchInitWithArrangement:(const char *)arrangement {\n    NSString *layoutKey = gamePreferenceKey(@"launcher.DM_TOUCH_LAYOUT"), *savedArrangement = readTouchLayoutFile();\n    DmPadLayout candidate = {0}; BOOL loaded = NO;\n    if (savedArrangement != nil && dm_pad_layout_parse(savedArrangement.UTF8String, &candidate)) { _arrangement = candidate; loaded = YES; }\n    if (!loaded) {\n        savedArrangement = [NSUserDefaults.standardUserDefaults stringForKey:layoutKey] ?: savedGamePreference(@"launcher.DM_TOUCH_LAYOUT");\n        if (savedArrangement && dm_pad_layout_parse(savedArrangement.UTF8String, &candidate)) { _arrangement = candidate; loaded = YES; writeTouchLayoutFile(savedArrangement); }\n    }\n    if (!loaded && arrangement && dm_pad_layout_parse(arrangement, &candidate)) { _arrangement = candidate; loaded = YES; }\n    if (!loaded) _arrangement = (DmPadLayout){0};\n    const char *toggleEnv = getenv("DM_TOUCH_TOGGLE");\n    NSString *savedToggles = toggleEnv ? nil : savedGamePreference(k_toggle_key);\n    [self setToggleMask:dm_pad_toggle_parse(toggleEnv ? toggleEnv : savedToggles.UTF8String)];\n    _customButtons = [NSMutableArray array]; _customLayers = [NSMutableArray array]; _customLabels = [NSMutableArray array]; _selectedCustom = -1;\n    _controlVisibility = [NSMutableDictionary dictionary];\n    id savedVisibility = savedGamePreference(k_control_visibility_key);\n    if ([savedVisibility isKindOfClass:NSDictionary.class]) [_controlVisibility addEntriesFromDictionary:savedVisibility];\n    NSDictionary *savedPresets = [NSUserDefaults.standardUserDefaults dictionaryForKey:gamePreferenceKey(k_touch_presets_key)];\n    _touchPresets = savedPresets ? [savedPresets mutableCopy] : [NSMutableDictionary dictionary];\n    _activeTouchPreset = [[NSUserDefaults.standardUserDefaults stringForKey:gamePreferenceKey(k_active_touch_preset_key)] copy];\n    _floatingLeftStick = [savedGamePreference(k_floating_stick_key) boolValue];\n    _swipeLookEnabled = [savedGamePreference(k_swipe_look_key) boolValue];\n    NSNumber *savedLookSensitivity = savedGamePreference(k_look_sensitivity_key);\n    _lookSensitivity = savedLookSensitivity ? fmin(fmax(savedLookSensitivity.doubleValue, 0.5), 10.0) : 1.0;\n    _controlScales = [NSMutableDictionary dictionary];\n    id savedScales = savedGamePreference(k_control_scales_key);\n    if ([savedScales isKindOfClass:NSDictionary.class]) for (int c = 0; c < DM_PAD_C_N; c++) {\n        NSNumber *n = savedScales[@(dm_pad_control_names[c])];\n        if ([n respondsToSelector:@selector(doubleValue)]) _controlScales[@(dm_pad_control_names[c])] = @(fmin(fmax(n.doubleValue, 0.55), 1.8));\n    }\n    id savedCustomButtons = savedGamePreference(k_custom_buttons_key);\n    if ([savedCustomButtons isKindOfClass:NSArray.class]) for (id item in savedCustomButtons) {\n        if (![item isKindOfClass:NSDictionary.class]) continue;\n        NSString *title = [item[@"title"] isKindOfClass:NSString.class] ? item[@"title"] : nil;\n        NSNumber *mask = [item[@"buttons"] isKindOfClass:NSNumber.class] ? item[@"buttons"] : nil;\n        if (!title.length || !mask.unsignedLongLongValue) continue;\n        CGFloat x = [item[@"x"] respondsToSelector:@selector(doubleValue)] ? [item[@"x"] doubleValue] : 0.5;\n        CGFloat y = [item[@"y"] respondsToSelector:@selector(doubleValue)] ? [item[@"y"] doubleValue] : 0.5;\n        CGFloat size = [item[@"size"] respondsToSelector:@selector(doubleValue)] ? [item[@"size"] doubleValue] : 1.0;\n        BOOL enabled = ![item[@"enabled"] respondsToSelector:@selector(boolValue)] || [item[@"enabled"] boolValue];\n        [_customButtons addObject:[@{@"title":title, @"buttons":mask, @"x":@(fmin(fmax(x, 0), 1)), @"y":@(fmin(fmax(y, 0), 1)), @"size":@(fmin(fmax(size, 0.55), 2.0)), @"enabled":@(enabled)} mutableCopy]];\n    }\n}\n- (void)customTouchSetupUI {\n    __weak DmGamepad *weakSelf = self;\n    _baseGameMenu = _menu.menu;\n    [self refreshTouchMenu];\n    _addButton = touchEditorButton(nil, @"plus"); _smallerButton = touchEditorButton(nil, @"minus.magnifyingglass");\n    _largerButton = touchEditorButton(nil, @"plus.magnifyingglass"); _deleteButton = touchEditorButton(nil, @"trash");\n    _undoButton = touchEditorButton(nil, @"arrow.uturn.backward"); _redoButton = touchEditorButton(nil, @"arrow.uturn.forward");\n    _cancelButton = touchEditorButton(@"Hủy", nil); _doneButton = touchEditorButton(@"Xong", nil);\n    _addButton.hidden = _smallerButton.hidden = _largerButton.hidden = _deleteButton.hidden = _undoButton.hidden = _redoButton.hidden = _cancelButton.hidden = _doneButton.hidden = YES;\n    [_addButton addAction:[UIAction actionWithHandler:^(UIAction *a) { (void)a; [weakSelf promptForCustomButton]; }] forControlEvents:UIControlEventTouchUpInside];\n    [_smallerButton addAction:[UIAction actionWithHandler:^(UIAction *a) { (void)a; [weakSelf resizeSelectedCustom:-0.1]; }] forControlEvents:UIControlEventTouchUpInside];\n    [_largerButton addAction:[UIAction actionWithHandler:^(UIAction *a) { (void)a; [weakSelf resizeSelectedCustom:0.1]; }] forControlEvents:UIControlEventTouchUpInside];\n    [_deleteButton addAction:[UIAction actionWithHandler:^(UIAction *a) { (void)a; [weakSelf deleteSelectedCustom]; }] forControlEvents:UIControlEventTouchUpInside];\n    [_undoButton addAction:[UIAction actionWithHandler:^(UIAction *a) { (void)a; [weakSelf undoTouchEdit]; }] forControlEvents:UIControlEventTouchUpInside];\n    [_redoButton addAction:[UIAction actionWithHandler:^(UIAction *a) { (void)a; [weakSelf redoTouchEdit]; }] forControlEvents:UIControlEventTouchUpInside];\n    [_cancelButton addAction:[UIAction actionWithHandler:^(UIAction *a) { (void)a; [weakSelf cancelTouchEditing]; }] forControlEvents:UIControlEventTouchUpInside];\n    [_doneButton addAction:[UIAction actionWithHandler:^(UIAction *a) { (void)a; [weakSelf finishTouchEditing]; }] forControlEvents:UIControlEventTouchUpInside];\n    for (UIButton *b in @[_addButton, _smallerButton, _largerButton, _deleteButton, _undoButton, _redoButton, _cancelButton, _doneButton]) [self addSubview:b];\n    for (NSDictionary *button in _customButtons) {\n        CAShapeLayer *shapeLayer = shape(_controls); CATextLayer *textLayer = label(shapeLayer, button[@"title"]);\n        [_customLayers addObject:shapeLayer]; [_customLabels addObject:textLayer];\n    }\n}\n- (void)saveCustomButtons {\n    if (_editingControls) { [self setNeedsLayout]; [self recompute]; return; }\n    NSUserDefaults *defaults = NSUserDefaults.standardUserDefaults;\n    [defaults setObject:_customButtons forKey:gamePreferenceKey(k_custom_buttons_key)]; [defaults synchronize];\n    [self updateActiveTouchPreset]; [self setNeedsLayout]; [self recompute];\n}\n- (NSDictionary *)touchPresetSnapshot {\n    NSMutableArray *buttons = [NSMutableArray arrayWithCapacity:_customButtons.count];\n    for (NSDictionary *button in _customButtons) [buttons addObject:[button copy]];\n    return @{@"layout":[self touchLayoutValue], @"buttons":buttons, @"scales":[_controlScales copy] ?: @{},\n             @"visibility":[_controlVisibility copy] ?: @{}, @"floatingStick":@(_floatingLeftStick),\n             @"swipeLook":@(_swipeLookEnabled), @"lookSensitivity":@(_lookSensitivity)};\n}\n- (void)saveTouchPresets {\n    NSUserDefaults *defaults = NSUserDefaults.standardUserDefaults;\n    [defaults setObject:_touchPresets forKey:gamePreferenceKey(k_touch_presets_key)];\n    if (_activeTouchPreset.length) [defaults setObject:_activeTouchPreset forKey:gamePreferenceKey(k_active_touch_preset_key)];\n    else [defaults removeObjectForKey:gamePreferenceKey(k_active_touch_preset_key)];\n    [defaults synchronize];\n}\n- (void)updateActiveTouchPreset {\n    if (_editingControls || !_activeTouchPreset.length || !_touchPresets[_activeTouchPreset]) return;\n    _touchPresets[_activeTouchPreset] = [self touchPresetSnapshot]; [self saveTouchPresets];\n}\n- (void)promptSaveTouchPreset {\n    UIAlertController *alert = [UIAlertController alertControllerWithTitle:@"Lưu Preset nút bấm" message:@"Lưu vị trí, kích thước và các nút Combo hiện tại thành 1 bộ Preset riêng." preferredStyle:UIAlertControllerStyleAlert];\n    [alert addTextFieldWithConfigurationHandler:^(UITextField *field) { field.placeholder = @"Tên Preset"; field.text = [NSString stringWithFormat:@"Bộ nút %lu", (unsigned long)_touchPresets.count + 1]; field.clearButtonMode = UITextFieldViewModeWhileEditing; }];\n    [alert addAction:[UIAlertAction actionWithTitle:@"Hủy" style:UIAlertActionStyleCancel handler:nil]];\n    __weak DmGamepad *weakSelf = self;\n    [alert addAction:[UIAlertAction actionWithTitle:@"Lưu" style:UIAlertActionStyleDefault handler:^(UIAlertAction *action) {\n        (void)action; DmGamepad *s = weakSelf; if (!s) return;\n        [s saveTouchLayout]; [s saveCustomButtons];\n        [NSUserDefaults.standardUserDefaults setObject:s->_controlScales forKey:gamePreferenceKey(k_control_scales_key)];\n        NSString *name = [alert.textFields.firstObject.text stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet];\n        if (!name.length) name = [NSString stringWithFormat:@"Bộ nút %lu", (unsigned long)s->_touchPresets.count + 1];\n        NSString *base = name; NSUInteger suffix = 2;\n        while (s->_touchPresets[name]) name = [NSString stringWithFormat:@"%@ (%lu)", base, (unsigned long)suffix++];\n        s->_activeTouchPreset = name; s->_touchPresets[name] = [s touchPresetSnapshot];\n        [s saveTouchPresets]; [s refreshTouchMenu];\n    }]];\n    [[self presentationController] presentViewController:alert animated:YES completion:nil];\n}\n- (void)selectTouchPreset:(NSString *)name {\n    NSDictionary *preset = _touchPresets[name]; if (![preset isKindOfClass:NSDictionary.class]) return;\n    NSUserDefaults *defaults = NSUserDefaults.standardUserDefaults;\n    NSString *layout = [preset[@"layout"] isKindOfClass:NSString.class] ? preset[@"layout"] : @"";\n    if (!dm_pad_layout_parse(layout.UTF8String, &_arrangement)) _arrangement = (DmPadLayout){0};\n    [defaults setObject:layout forKey:gamePreferenceKey(@"launcher.DM_TOUCH_LAYOUT")]; writeTouchLayoutFile(layout);\n    [_customButtons removeAllObjects];\n    for (id button in ([preset[@"buttons"] isKindOfClass:NSArray.class] ? preset[@"buttons"] : @[])) if ([button isKindOfClass:NSDictionary.class]) [_customButtons addObject:[button mutableCopy]];\n    _controlScales = [([preset[@"scales"] isKindOfClass:NSDictionary.class] ? preset[@"scales"] : @{}) mutableCopy];\n    _controlVisibility = [([preset[@"visibility"] isKindOfClass:NSDictionary.class] ? preset[@"visibility"] : @{}) mutableCopy];\n    _floatingLeftStick = [preset[@"floatingStick"] boolValue]; _swipeLookEnabled = [preset[@"swipeLook"] boolValue];\n    NSNumber *sensitivity = [preset[@"lookSensitivity"] isKindOfClass:NSNumber.class] ? preset[@"lookSensitivity"] : @1.0;\n    _lookSensitivity = fmin(fmax(sensitivity.doubleValue, 0.5), 10.0);\n    [defaults setObject:_customButtons forKey:gamePreferenceKey(k_custom_buttons_key)]; [defaults setObject:_controlScales forKey:gamePreferenceKey(k_control_scales_key)];\n    [defaults setObject:_controlVisibility forKey:gamePreferenceKey(k_control_visibility_key)]; [defaults setObject:@(_floatingLeftStick) forKey:gamePreferenceKey(k_floating_stick_key)];\n    [defaults setObject:@(_swipeLookEnabled) forKey:gamePreferenceKey(k_swipe_look_key)]; [defaults setObject:@(_lookSensitivity) forKey:gamePreferenceKey(k_look_sensitivity_key)];\n    _activeTouchPreset = [name copy]; [self saveTouchPresets]; [defaults synchronize];\n    _geoValid = NO; _selectedCustom = -1; _editingControl = -1;\n    [self ensureCustomButtonLayers]; [self reset]; [self applyLayout]; [self setNeedsLayout]; [self refreshTouchMenu];\n}\n- (void)confirmDeleteActiveTouchPreset {\n    NSString *name = _activeTouchPreset; if (!name.length || !_touchPresets[name]) return;\n    UIAlertController *alert = [UIAlertController alertControllerWithTitle:@"Xóa Preset nút bấm?" message:[NSString stringWithFormat:@"Xóa bộ nút \\u201c%@\\u201d?", name] preferredStyle:UIAlertControllerStyleAlert];\n    [alert addAction:[UIAlertAction actionWithTitle:@"Hủy" style:UIAlertActionStyleCancel handler:nil]];\n    __weak DmGamepad *weakSelf = self;\n    [alert addAction:[UIAlertAction actionWithTitle:@"Xóa" style:UIAlertActionStyleDestructive handler:^(UIAlertAction *action) {\n        (void)action; DmGamepad *s = weakSelf; if (!s) return;\n        [s->_touchPresets removeObjectForKey:name]; s->_activeTouchPreset = nil; [s saveTouchPresets]; [s refreshTouchMenu];\n    }]];\n    [[self presentationController] presentViewController:alert animated:YES completion:nil];\n}\n- (BOOL)controlVisible:(int)control {\n    if (control < 0 || control >= DM_PAD_C_N) return YES;\n    NSNumber *value = _controlVisibility[@(dm_pad_control_names[control])]; return !value || value.boolValue;\n}\n- (void)setControlVisible:(int)control visible:(BOOL)visible {\n    if (control < 0 || control >= DM_PAD_C_N) return;\n    _controlVisibility[@(dm_pad_control_names[control])] = @(visible);\n    [NSUserDefaults.standardUserDefaults setObject:_controlVisibility forKey:gamePreferenceKey(k_control_visibility_key)];\n    [self updateActiveTouchPreset]; [self reset]; [self applyLayout]; [self setNeedsLayout]; [self refreshTouchMenu];\n}\nstatic inline UIAction *keepMenuOpen(UIAction *act) {\n    if (@available(iOS 16.0, *)) act.attributes |= UIMenuElementAttributesKeepsMenuPresented;\n    return act;\n}\n- (void)refreshTouchMenu {\n    if (!_menu) return;\n    if (!_baseGameMenu) _baseGameMenu = _menu.menu;\n    if (!_baseGameMenu) return;\n    __weak DmGamepad *weakSelf = self;\n    NSMutableArray<UIMenuElement *> *items = [NSMutableArray array];\n    static NSString *const titles[DM_PAD_C_N] = {@"Cụm nút ABXY", @"A", @"B", @"X", @"Y", @"Cần gạt trái", @"Phím mũi tên (D-pad)", @"ZL", @"L", @"ZR", @"R", @"L3", @"R3", @"Nút Trừ (−)", @"Nút Cộng (+)"};\n    for (int c = DM_PAD_C_A; c < DM_PAD_C_N; c++) {\n        int control = c; BOOL enabled = [self controlVisible:control];\n        [items addObject:keepMenuOpen([UIAction actionWithTitle:[NSString stringWithFormat:@"%@%@", enabled ? @"\\u2713 " : @"", titles[c]] image:nil identifier:nil handler:^(UIAction *a) {\n            (void)a; DmGamepad *s = weakSelf; if (s) [s setControlVisible:control visible:![s controlVisible:control]];\n        }])];\n    }\n    [items addObject:keepMenuOpen([UIAction actionWithTitle:[NSString stringWithFormat:@"%@Cần trái tự do (Floating)", _floatingLeftStick ? @"\\u2713 " : @""] image:nil identifier:nil handler:^(UIAction *a) {\n        (void)a; DmGamepad *s = weakSelf; if (!s) return;\n        s->_floatingLeftStick = !s->_floatingLeftStick; [NSUserDefaults.standardUserDefaults setObject:@(s->_floatingLeftStick) forKey:gamePreferenceKey(k_floating_stick_key)];\n        [s updateActiveTouchPreset]; [s reset]; [s setNeedsLayout]; [s refreshTouchMenu];\n    }])];\n    [items addObject:keepMenuOpen([UIAction actionWithTitle:[NSString stringWithFormat:@"%@Vuốt xoay góc nhìn", _swipeLookEnabled ? @"\\u2713 " : @""] image:nil identifier:nil handler:^(UIAction *a) {\n        (void)a; DmGamepad *s = weakSelf; if (!s) return;\n        s->_swipeLookEnabled = !s->_swipeLookEnabled; [NSUserDefaults.standardUserDefaults setObject:@(s->_swipeLookEnabled) forKey:gamePreferenceKey(k_swipe_look_key)];\n        [s updateActiveTouchPreset]; [s reset]; [s refreshTouchMenu];\n    }])];\n    NSMutableArray<UIMenuElement *> *sensitivityItems = [NSMutableArray array];\n    for (NSNumber *value in @[@0.5, @0.75, @1.0, @1.5, @2.0, @3.0, @4.0, @5.0, @7.5, @10.0]) {\n        double level = value.doubleValue;\n        [sensitivityItems addObject:keepMenuOpen([UIAction actionWithTitle:[NSString stringWithFormat:@"%@%.3gx", fabs(_lookSensitivity - level) < 0.001 ? @"\\u2713 " : @"", level] image:nil identifier:nil handler:^(UIAction *a) {\n            (void)a; DmGamepad *s = weakSelf; if (!s) return;\n            s->_lookSensitivity = level; [NSUserDefaults.standardUserDefaults setObject:@(level) forKey:gamePreferenceKey(k_look_sensitivity_key)];\n            [s updateActiveTouchPreset]; [s refreshTouchMenu];\n        }])];\n    }\n    [items addObject:[UIMenu menuWithTitle:@"Độ nhạy xoay góc nhìn" children:sensitivityItems]];\n    NSMutableArray<UIMenuElement *> *presetItems = [NSMutableArray array];\n    for (NSString *name in [[_touchPresets allKeys] sortedArrayUsingSelector:@selector(localizedCaseInsensitiveCompare:)]) {\n        BOOL selected = [_activeTouchPreset isEqualToString:name];\n        [presetItems addObject:keepMenuOpen([UIAction actionWithTitle:[NSString stringWithFormat:@"%@%@", selected ? @"\\u2713 " : @"", name] image:nil identifier:nil handler:^(UIAction *a) {\n            (void)a; [weakSelf selectTouchPreset:name];\n        }])];\n    }\n    [presetItems addObject:[UIAction actionWithTitle:@"Lưu bố cục hiện tại… " image:[UIImage systemImageNamed:@"plus"] identifier:nil handler:^(UIAction *a) { (void)a; [weakSelf promptSaveTouchPreset]; }]];\n    if (_activeTouchPreset.length && _touchPresets[_activeTouchPreset]) {\n        NSString *activeName = _activeTouchPreset;\n        [presetItems addObject:[UIAction actionWithTitle:[NSString stringWithFormat:@"Xóa \\u201c%@\\u201d…", activeName] image:[UIImage systemImageNamed:@"trash"] identifier:nil handler:^(UIAction *a) { (void)a; [weakSelf confirmDeleteActiveTouchPreset]; }]];\n    }\n    UIMenu *presets = [UIMenu menuWithTitle:@"Bộ Preset nút bấm" children:presetItems];\n    for (NSUInteger i = 0; i < _customButtons.count; i++) {\n        NSUInteger index = i; NSDictionary *button = _customButtons[i];\n        BOOL enabled = ![button[@"enabled"] respondsToSelector:@selector(boolValue)] || [button[@"enabled"] boolValue];\n        [items addObject:keepMenuOpen([UIAction actionWithTitle:[NSString stringWithFormat:@"%@%@ (Combo)", enabled ? @"\\u2713 " : @"", button[@"title"] ?: @"Button"] image:nil identifier:nil handler:^(UIAction *a) {\n            (void)a; DmGamepad *s = weakSelf; if (!s || index >= s->_customButtons.count) return;\n            NSMutableDictionary *b = s->_customButtons[index]; b[@"enabled"] = @(![b[@"enabled"] boolValue]);\n            [s reset]; [s saveCustomButtons]; [s refreshTouchMenu];\n        }])];\n    }\n    UIMenu *visibility = [UIMenu menuWithTitle:@"Ẩn / Hiện từng nút" children:items];\n    UIAction *editControls = [UIAction actionWithTitle:@"Chỉnh bố cục & nút Combo…" image:[UIImage systemImageNamed:@"slider.horizontal.3"] identifier:nil handler:^(UIAction *a) { (void)a; [weakSelf beginTouchEditing]; }];\n    UIAction *resetControls = [UIAction actionWithTitle:@"Đặt lại bố cục nút gốc…" image:[UIImage systemImageNamed:@"arrow.counterclockwise"] identifier:nil handler:^(UIAction *a) { (void)a; [weakSelf confirmResetTouchLayout]; }];\n    NSMutableArray<UIMenuElement *> *children = [_baseGameMenu.children mutableCopy] ?: [NSMutableArray array];\n    [children addObjectsFromArray:@[presets, visibility, editControls, resetControls]];\n    _menu.menu = [_baseGameMenu menuByReplacingChildren:children];\n}\n- (void)ensureCustomButtonLayers {\n    while (_customLayers.count < _customButtons.count) { NSDictionary *b = _customButtons[_customLayers.count]; CAShapeLayer *s = shape(_controls); CATextLayer *t = label(s, b[@"title"]); [_customLayers addObject:s]; [_customLabels addObject:t]; }\n    while (_customLayers.count > _customButtons.count) { [_customLayers.lastObject removeFromSuperlayer]; [_customLayers removeLastObject]; [_customLabels removeLastObject]; }\n}\n- (void)beginTouchEditing { [self reset]; _editOriginal = [self touchEditSnapshot]; _editUndo = [NSMutableArray array]; _editRedo = [NSMutableArray array]; _editingControls = YES; _selectedCustom = -1; _editingControl = -1; [self ensureCustomButtonLayers]; [self setNeedsLayout]; }\n- (NSDictionary *)touchEditSnapshot { NSMutableArray *buttons = [NSMutableArray arrayWithCapacity:_customButtons.count]; for (NSDictionary *button in _customButtons) [buttons addObject:[button copy]]; return @{ @"layout": [self touchLayoutValue], @"buttons": buttons, @"scales": [_controlScales copy] ?: @{} }; }\n- (BOOL)touchEditSnapshot:(NSDictionary *)a equals:(NSDictionary *)b { return [a[@"layout"] isEqual:b[@"layout"]] && [a[@"buttons"] isEqual:b[@"buttons"]] && [a[@"scales"] isEqual:b[@"scales"]]; }\n- (void)recordTouchEditFrom:(NSDictionary *)before { if (!_editingControls || !before) return; NSDictionary *after = [self touchEditSnapshot]; if ([self touchEditSnapshot:before equals:after]) return; [_editUndo addObject:before]; if (_editUndo.count > 40) [_editUndo removeObjectAtIndex:0]; [_editRedo removeAllObjects]; [self setNeedsLayout]; }\n- (void)applyTouchEditSnapshot:(NSDictionary *)snapshot {\n    if (![snapshot isKindOfClass:NSDictionary.class]) return;\n    NSString *layout = [snapshot[@"layout"] isKindOfClass:NSString.class] ? snapshot[@"layout"] : @"";\n    if (!dm_pad_layout_parse(layout.UTF8String, &_arrangement)) _arrangement = (DmPadLayout){0};\n    [_customButtons removeAllObjects];\n    for (id button in ([snapshot[@"buttons"] isKindOfClass:NSArray.class] ? snapshot[@"buttons"] : @[])) if ([button isKindOfClass:NSDictionary.class]) [_customButtons addObject:[button mutableCopy]];\n    _controlScales = [([snapshot[@"scales"] isKindOfClass:NSDictionary.class] ? snapshot[@"scales"] : @{}) mutableCopy];\n    _selectedCustom = -1; _editingControl = -1; _geoValid = NO;\n    [self ensureCustomButtonLayers]; [self applyLayout]; [self setNeedsLayout]; [self recompute];\n}\n- (void)undoTouchEdit { if (!_editUndo.count) return; NSDictionary *c = [self touchEditSnapshot], *p = _editUndo.lastObject; [_editUndo removeLastObject]; [_editRedo addObject:c]; [self applyTouchEditSnapshot:p]; }\n- (void)redoTouchEdit { if (!_editRedo.count) return; NSDictionary *c = [self touchEditSnapshot], *n = _editRedo.lastObject; [_editRedo removeLastObject]; [_editUndo addObject:c]; [self applyTouchEditSnapshot:n]; }\n- (void)cancelTouchEditing { [self applyTouchEditSnapshot:_editOriginal]; _editingControls = NO; _editOriginal = nil; [_editUndo removeAllObjects]; [_editRedo removeAllObjects]; [self reset]; [self setNeedsLayout]; }\n- (void)finishTouchEditing { [self reset]; _editingControls = NO; _selectedCustom = -1; [self saveTouchLayout]; [self saveCustomButtons]; NSUserDefaults *d = NSUserDefaults.standardUserDefaults; [d setObject:_controlScales forKey:gamePreferenceKey(k_control_scales_key)]; [self updateActiveTouchPreset]; [d synchronize]; _editOriginal = nil; [_editUndo removeAllObjects]; [_editRedo removeAllObjects]; [self setNeedsLayout]; }\n- (void)deleteSelectedCustom { if (_selectedCustom < 0 || _selectedCustom >= (NSInteger)_customButtons.count) return; NSDictionary *before = _editingControls ? [self touchEditSnapshot] : nil; [_customButtons removeObjectAtIndex:(NSUInteger)_selectedCustom]; _selectedCustom = -1; [self ensureCustomButtonLayers]; [self saveCustomButtons]; [self recordTouchEditFrom:before]; [self setNeedsLayout]; }\n- (void)confirmResetTouchLayout {\n    UIAlertController *alert = [UIAlertController alertControllerWithTitle:@"Đặt lại bố cục nút gốc?" message:@"Khôi phục toàn bộ nút về vị trí, kích thước mặc định và xóa các nút Combo của game này?" preferredStyle:UIAlertControllerStyleAlert];\n    [alert addAction:[UIAlertAction actionWithTitle:@"Hủy" style:UIAlertActionStyleCancel handler:nil]];\n    __weak DmGamepad *weakSelf = self;\n    [alert addAction:[UIAlertAction actionWithTitle:@"Đặt lại" style:UIAlertActionStyleDestructive handler:^(UIAlertAction *action) { (void)action; DmGamepad *s = weakSelf; if (!s) return; s->_arrangement = (DmPadLayout){0}; [s->_controlScales removeAllObjects]; [NSUserDefaults.standardUserDefaults removeObjectForKey:gamePreferenceKey(k_control_scales_key)]; [s->_customButtons removeAllObjects]; s->_editingControls = NO; s->_selectedCustom = -1; s->_editingControl = -1; [s saveTouchLayout]; [s saveCustomButtons]; [s ensureCustomButtonLayers]; [s reset]; [s setNeedsLayout]; [s refreshTouchMenu]; }]];\n    [[self presentationController] presentViewController:alert animated:YES completion:nil];\n}\n- (void)resizeSelectedCustom:(CGFloat)delta {\n    if (_selectedCustom >= 0 && _selectedCustom < (NSInteger)_customButtons.count) { NSDictionary *before = _editingControls ? [self touchEditSnapshot] : nil; NSMutableDictionary *b = _customButtons[(NSUInteger)_selectedCustom]; b[@"size"] = @(fmin(fmax([b[@"size"] doubleValue] + delta, 0.55), 2.0)); [self saveCustomButtons]; [self recordTouchEditFrom:before]; return; }\n    if (_editingControl < 0 || _editingControl >= DM_PAD_C_N) return;\n    NSDictionary *before = _editingControls ? [self touchEditSnapshot] : nil; NSString *name = @(dm_pad_control_names[_editingControl]); CGFloat size = [_controlScales[name] respondsToSelector:@selector(doubleValue)] ? _controlScales[name].doubleValue : 1.0;\n    _controlScales[name] = @(fmin(fmax(size + delta, 0.55), 1.8));\n    if (!_editingControls) [NSUserDefaults.standardUserDefaults setObject:_controlScales forKey:gamePreferenceKey(k_control_scales_key)];\n    [self updateActiveTouchPreset]; _geoValid = NO; [self setNeedsLayout]; [self recompute]; [self recordTouchEditFrom:before];\n}\n- (NSString *)touchLayoutValue {\n    NSMutableString *value = [NSMutableString stringWithString:@"2"]; static NSString *const sets[] = {@"2d", @"3d", @"2s", @"3s"}; BOOL any = NO;\n    for (int s = 0; s < DM_PAD_SET_N; s++) { BOOL setHasValues = NO; for (int c = 0; c < DM_PAD_C_N; c++) if (_arrangement.dx[s][c] || _arrangement.dy[s][c]) { if (!setHasValues) [value appendFormat:@";%@", sets[s]]; [value appendFormat:@"/%s:%d,%d", dm_pad_control_names[c], _arrangement.dx[s][c], _arrangement.dy[s][c]]; setHasValues = any = YES; } }\n    return any ? value : @"";\n}\n- (void)saveTouchLayout {\n    NSString *value = [self touchLayoutValue], *key = gamePreferenceKey(@"launcher.DM_TOUCH_LAYOUT");\n    if (!_editingControls) { NSUserDefaults *d = NSUserDefaults.standardUserDefaults; [d setObject:value forKey:key]; [d synchronize]; writeTouchLayoutFile(value); [self updateActiveTouchPreset]; }\n    _opts.layout = &_arrangement; _optsPortrait.layout = &_arrangement; _geoValid = NO; [self setNeedsLayout];\n}\n- (int)editControlAt:(CGPoint)p { DmPadHit hit = dm_pad_hit(self.geo, _full, _layout.separated, _tap, YES, p); if (hit.kind == DM_PAD_HIT_KEY) return hit.key; if (hit.kind == DM_PAD_HIT_FACE) { uint64_t m = [self faceAt:p]; for (int b = B_A; b <= B_Y; b++) if (m & (1ull << b)) return DM_PAD_C_A + b; return DM_PAD_C_FACE; } if (hit.kind == DM_PAD_HIT_STICK) return DM_PAD_C_STICK; if (hit.kind == DM_PAD_HIT_DPAD) return DM_PAD_C_DPAD; return -1; }\n- (UIViewController *)presentationController { UIViewController *vc = self.window.rootViewController; while (vc.presentedViewController) vc = vc.presentedViewController; return vc; }\n- (void)promptForCustomButton {\n    UIAlertController *a = [UIAlertController alertControllerWithTitle:@"Tạo nút Combo mới" message:@"Đặt tên ngắn cho nút (VD: Cứa lòng, Chọc khe), sau đó chọn 1 hoặc nhiều phím Switch kết hợp." preferredStyle:UIAlertControllerStyleAlert];\n    [a addTextFieldWithConfigurationHandler:^(UITextField *f) { f.placeholder = @"Tên nút (VD: Cứa lòng)"; f.text = @"Combo"; f.clearButtonMode = UITextFieldViewModeWhileEditing; }];\n    [a addAction:[UIAlertAction actionWithTitle:@"Hủy" style:UIAlertActionStyleCancel handler:nil]];\n    __weak DmGamepad *weakSelf = self;\n    [a addAction:[UIAlertAction actionWithTitle:@"Chọn phím kết hợp" style:UIAlertActionStyleDefault handler:^(UIAlertAction *action) { (void)action; NSString *title = [a.textFields.firstObject.text stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet]; if (!title.length) title = @"Combo"; [weakSelf showCustomButtonPicker:title mask:0]; }]];\n    [[self presentationController] presentViewController:a animated:YES completion:nil];\n}\n- (void)showCustomButtonPicker:(NSString *)title mask:(uint64_t)mask {\n    static NSArray<NSDictionary *> *options; static dispatch_once_t once;\n    dispatch_once(&once, ^{ NSArray *names = @[@"A", @"B", @"X", @"Y", @"L3", @"R3", @"L", @"R", @"ZL", @"ZR", @"+", @"\\u2212", @"Left", @"Up", @"Right", @"Down"]; NSMutableArray *o = [NSMutableArray array]; for (NSUInteger i = 0; i < names.count; i++) [o addObject:@{@"name":names[i], @"bit":@(1ull << i)}]; options = o; });\n    NSMutableArray<NSString *> *picked = [NSMutableArray array]; for (NSDictionary *o in options) if (mask & [o[@"bit"] unsignedLongLongValue]) [picked addObject:o[@"name"]];\n    UIAlertController *a = [UIAlertController alertControllerWithTitle:[NSString stringWithFormat:@"Phím cho nút %@", title] message:picked.count ? [picked componentsJoinedByString:@" + "] : @"Chạm từng phím bên dưới để thêm hoặc bỏ." preferredStyle:UIAlertControllerStyleAlert];\n    __weak DmGamepad *weakSelf = self;\n    for (NSDictionary *o in options) { NSString *name = o[@"name"]; uint64_t bit = [o[@"bit"] unsignedLongLongValue]; [a addAction:[UIAlertAction actionWithTitle:(mask & bit) ? [NSString stringWithFormat:@"\\u2713 %@", name] : name style:UIAlertActionStyleDefault handler:^(UIAlertAction *action) { (void)action; dispatch_async(dispatch_get_main_queue(), ^{ [weakSelf showCustomButtonPicker:title mask:mask ^ bit]; }); }]]; }\n    UIAlertAction *done = [UIAlertAction actionWithTitle:@"Lưu nút Combo" style:UIAlertActionStyleDefault handler:^(UIAlertAction *action) { (void)action; DmGamepad *s = weakSelf; if (!s || !mask) return; NSDictionary *before = s->_editingControls ? [s touchEditSnapshot] : nil; NSUInteger i = s->_customButtons.count; CGFloat x = fmin(fmax(0.5 + ((CGFloat)(i % 3) - 1) * 0.12, 0.08), 0.92), y = fmin(fmax(0.52 + (CGFloat)(i / 3) * 0.14, 0.08), 0.92); [s->_customButtons addObject:[@{@"title":title, @"buttons":@(mask), @"x":@(x), @"y":@(y), @"size":@1.0, @"enabled":@YES} mutableCopy]]; [s ensureCustomButtonLayers]; s->_selectedCustom = (NSInteger)i; [s saveCustomButtons]; [s recordTouchEditFrom:before]; [s refreshTouchMenu]; }];\n    done.enabled = mask != 0; [a addAction:done]; [a addAction:[UIAlertAction actionWithTitle:@"Hủy" style:UIAlertActionStyleCancel handler:nil]];\n    [[self presentationController] presentViewController:a animated:YES completion:nil];\n}\n- (void)setToggleMask:(unsigned)mask { _toggleControls = mask; uint64_t keys = 0; for (int c = 0; c < DM_PAD_C_N; c++) if (mask & (1u << c)) keys |= 1ull << (c >= DM_PAD_C_A && c <= DM_PAD_C_Y ? B_A + (c - DM_PAD_C_A) : lockedKey(c)); _toggle = keys; _latched &= keys; }\n- (unsigned)toggleMask { return _toggleControls; }\n- (void)setToggle:(int)control on:(BOOL)on { if (control < 0 || control >= DM_PAD_C_N || !dm_pad_toggleable(control)) return; unsigned mask = on ? _toggleControls | 1u << control : _toggleControls & ~(1u << control); [self setToggleMask:mask]; [self recompute]; char value[128]; dm_pad_toggle_encode(mask, value, sizeof value); NSString *pk = gamePreferenceKey(k_toggle_key); if (*value) { [NSUserDefaults.standardUserDefaults setObject:@(value) forKey:pk]; setenv("DM_TOUCH_TOGGLE", value, 1); } else { [NSUserDefaults.standardUserDefaults removeObjectForKey:pk]; unsetenv("DM_TOUCH_TOGGLE"); } }\n@end\n\n// Weak compatibility stubs for Windows v1.5.2 linker\n__attribute__((weak)) void dm_prewarm_upload_schedule(void) {}\n__attribute__((weak)) void dm_cheat_scanner_teardown(void) {}\n'

L, R = chr(91), chr(93)
def b(s):
    for tok, ph in [("1ull <<", "__ULLSHL__"), ("1u <<", "__USHL__"), ("<< 8", "__SHL8__"), ("<< 40", "__SHL40__"), (">> 8", "__SHR8__")]:
        s = s.replace(tok, ph)
    s = s.replace("<<", L).replace(">>", R)
    for tok, ph in [("1ull <<", "__ULLSHL__"), ("1u <<", "__USHL__"), ("<< 8", "__SHL8__"), ("<< 40", "__SHL40__"), (">> 8", "__SHR8__")]:
        s = s.replace(ph, tok)
    return s
def find_sources(root_dir):
    for p in pathlib.Path(root_dir).rglob("DmGamepad.m"):
        return p.parent
    return None
def patch_geometry(geo_path):
    txt = geo_path.read_text(encoding="utf-8")
    if "DM_PAD_OFFSET_SCALE" in txt:
        print("  [SKIP] DmPadGeometry.h is already patched.")
        return
    bak = geo_path.with_suffix(".h.bak")
    if not bak.exists(): shutil.copy2(geo_path, bak)
    reps = [
        ("#include <math.h>", "#include <math.h>\n#include <stdint.h>"),
        (b("typedef struct { signed char dx<<DM_PAD_SET_N>><<DM_PAD_C_N>>, dy<<DM_PAD_SET_N>><<DM_PAD_C_N>>; } DmPadLayout;"),
         b("typedef struct { int32_t dx<<DM_PAD_SET_N>><<DM_PAD_C_N>>, dy<<DM_PAD_SET_N>><<DM_PAD_C_N>>; } DmPadLayout;")),
        (b("CGPoint click<<2>>; CGFloat clickR;"), b("CGPoint click<<2>>; CGFloat clickR, clickSize<<2>>;")),
        (b("CGPoint faceKey<<4>>;"), b("CGPoint faceKey<<4>>; CGFloat faceKeyR<<4>>, faceKeyHitR<<4>>;")),
        ("g.faceHitR = MAX(g.faceR * 1.25, sep ? 22 : 0);",
         b("g.faceHitR = MAX(g.faceR * 1.25, sep ? 22 : 0);\n    for (int i = 0; i < 4; i++) { g.faceKeyR<<i>> = g.faceR; g.faceKeyHitR<<i>> = g.faceHitR; }")),
        ("g.clickR = DM_PAD_CLICK_R * u;",
         b("g.clickR = DM_PAD_CLICK_R * u;\n    for (int i = 0; i < 2; i++) g.clickSize<<i>> = g.clickR;")),
        (b("dm_pad_face_key(g, i), g->faceR,"), b("dm_pad_face_key(g, i), g->faceKeyR<<i>>,")),
        (b("g->click<<i>>, g->clickR,"), b("g->click<<i>>, g->clickSize<<i>>,")),
        ("enum { DM_PAD_LAYOUT_MAX = 1024, DM_PAD_STEP_MAX = 64 };",
         "enum { DM_PAD_LAYOUT_MAX = 8192, DM_PAD_STEP_MAX = 1000000, DM_PAD_OFFSET_SCALE = 100 };"),
        ("static inline BOOL dm_pad_parse_step(const char *_Nonnull *_Nonnull pp, signed char *out) {\n    const char *p = *pp; int sign = 1, v = 0, digits = 0;\n    if (*p == '-') { sign = -1; p++; }\n    while (*p >= '0' && *p <= '9') { if (++digits > 3) return NO; v = v * 10 + (*p++ - '0'); }\n    if (!digits || v > DM_PAD_STEP_MAX) return NO;\n    *out = (signed char)(sign * v); *pp = p;\n    return YES;\n}",
         "static inline BOOL dm_pad_parse_step(const char *_Nonnull *_Nonnull pp, int32_t *out, int version) {\n    const char *p = *pp; int sign = 1, v = 0, digits = 0;\n    if (*p == '-') { sign = -1; p++; }\n    while (*p >= '0' && *p <= '9') { if (++digits > 7) return NO; v = v * 10 + (*p++ - '0'); }\n    if (!digits || v > (version == 1 ? 64 : DM_PAD_STEP_MAX)) return NO;\n    *out = (int32_t)(sign * v * (version == 1 ? DM_PAD_OFFSET_SCALE : 1)); *pp = p;\n    return YES;\n}"),
        (b("if (strnlen(v, DM_PAD_LAYOUT_MAX + 1) > DM_PAD_LAYOUT_MAX || v<<0>> != '1' || (v<<1>> && v<<1>> != ';')) return NO;"),
         b("if (strnlen(v, DM_PAD_LAYOUT_MAX + 1) > DM_PAD_LAYOUT_MAX || (v<<0>> != '1' && v<<0>> != '2') || (v<<1>> && v<<1>> != ';')) return NO;\n    int version = v<<0>> - '0';")),
        ("signed char dx, dy;\n            if (!n || *p != ':') return NO;\n            p++;\n            if (!dm_pad_parse_step(&p, &dx) || *p != ',') return NO;\n            p++;\n            if (!dm_pad_parse_step(&p, &dy)) return NO;",
         "int32_t dx, dy;\n            if (!n || *p != ':') return NO;\n            p++;\n            if (!dm_pad_parse_step(&p, &dx, version) || *p != ',') return NO;\n            p++;\n            if (!dm_pad_parse_step(&p, &dy, version)) return NO;"),
        (b("return dm_pad_dist(p, g->click<<c - DM_PAD_C_L3>>) / MAX(g->clickR * 1.35, sep ? 22 : 0);"),
         b("return dm_pad_dist(p, g->click<<c - DM_PAD_C_L3>>) / MAX(g->clickSize<<c - DM_PAD_C_L3>> * 1.35, sep ? 22 : 0);")),
        ("MAX(g->faceR * 1.6, g->faceHitR)", b("MAX(g->faceKeyR<<i>> * 1.6, g->faceKeyHitR<<i>>)")),
        (b("top = MAX(top, g->click<<1>>.y + g->clickR);"), b("top = MAX(top, g->click<<1>>.y + MAX(g->clickSize<<0>>, g->clickSize<<1>>));"))
    ]
    for old, new in reps:
        assert old in txt, f"Pattern not found in DmPadGeometry.h: {old[:45]}"
        txt = txt.replace(old, new, 1)
    toggles = b("""
static inline BOOL dm_pad_toggleable(int c) { return (c >= DM_PAD_C_A && c <= DM_PAD_C_Y) || (c >= DM_PAD_C_ZL && c <= DM_PAD_C_PLUS); }
static inline unsigned dm_pad_toggle_parse(const char *_Nullable v) {
    if (!v || !*v || strnlen(v, DM_PAD_LAYOUT_MAX + 1) > DM_PAD_LAYOUT_MAX) return 0;
    unsigned mask = 0;
    for (const char *p = v; *p; ) {
        const char *name = p; while (*p && *p != ',') p++;
        int c = dm_pad_name_index(name, (size_t)(p - name), dm_pad_control_names, DM_PAD_C_N);
        if (c >= 0 && dm_pad_toggleable(c)) mask |= 1u << c;
        if (*p == ',') p++;
    }
    return mask;
}
static inline void dm_pad_toggle_encode(unsigned mask, char *_Nonnull out, size_t size) {
    size_t n = 0; if (size) out<<0>> = 0;
    for (int c = 0; c < DM_PAD_C_N; c++) if ((mask & (1u << c)) && dm_pad_toggleable(c)) {
        int w = snprintf(out + n, size - n, "%s%s", n ? "," : "", dm_pad_control_names<<c>>);
        if (w < 0 || (size_t)w >= size - n) { out<<n>> = 0; return; }
        n += (size_t)w;
    }
}
""")
    assert "// The drawn shapes (dm_pad_shapes ids)" in txt
    txt = txt.replace("// The drawn shapes (dm_pad_shapes ids)", toggles + "\n// The drawn shapes (dm_pad_shapes ids)", 1)
    s_arr = txt.index("static inline void dm_pad_arrange(")
    e_arr = txt.index("// The geometry the gamepad draws")
    new_arr = """static inline void dm_pad_arrange(DmPadGeo *g, BOOL full, BOOL separated, const DmPadLayout *layout) {
    int set = (separated ? DM_PAD_SET_2D_SPLIT : DM_PAD_SET_2D) + (full ? 1 : 0);
    CGFloat step = MAX(g->faceR / 2, 1) / DM_PAD_OFFSET_SCALE;
    const unsigned keys = 1u << DM_PAD_C_A | 1u << DM_PAD_C_B | 1u << DM_PAD_C_X | 1u << DM_PAD_C_Y;
    for (int c = 0; c < DM_PAD_C_N; c++) if (dm_pad_control_drawn(c, full) && (layout->dx[set][c] || layout->dy[set][c])) {
        dm_pad_move(g, c, layout->dx[set][c] * step, layout->dy[set][c] * step);
        CGPoint d = dm_pad_clamp(g, full, c);
        dm_pad_move(g, c, d.x, d.y);
        g->moved |= 1u << c;
        if ((1u << c) & keys) g->faceSplit = YES;
    }
}
"""
    txt = txt[:s_arr] + new_arr + txt[e_arr:]
    txt = txt.replace("if (layout.customControlsFullBounds && bounds.size.width > bounds.size.height && !layout.separated) g.customBounds = bounds;",
                      "if (!CGRectIsEmpty(layout.controls)) g.customBounds = g.safe;", 1)
    geo_path.write_text(txt, encoding="utf-8")
    print("  [OK] DmPadGeometry.h patched successfully.")
def patch_gamepad(gp_path, mod_inc_path):
    stale_m = gp_path.parent / ("DmCustomTouch.inc" + ".m")
    if stale_m.exists():
        stale_m.unlink()
    shutil.copy2(mod_inc_path, gp_path.parent / "DmCustomTouch.inc")
    txt = gp_path.read_text(encoding="utf-8").replace("\r\n", "\n")
    if "DmCustomTouch.inc" in txt:
        print("  [SKIP] DmGamepad.m is already patched.")
        return
    bak = gp_path.with_suffix(".m.bak")
    if not bak.exists(): shutil.copy2(gp_path, bak)
    ivars = """
    UITouch *_lookTouch; CGPoint _lookLast, _lookVector; CFTimeInterval _lookLastTime; unsigned _lookGen;
    uint64_t _toggle, _latched;
    unsigned _toggleControls;
    NSMutableArray<NSMutableDictionary *> *_customButtons;
    NSMutableArray<CAShapeLayer *> *_customLayers;
    NSMutableArray<CATextLayer *> *_customLabels;
    NSMutableDictionary<NSString *, NSNumber *> *_controlVisibility;
    UIMenu *_baseGameMenu;
    BOOL _floatingLeftStick, _swipeLookEnabled;
    CGFloat _lookSensitivity;
    NSMutableDictionary<NSString *, NSDictionary *> *_touchPresets;
    NSString *_activeTouchPreset;
    CGPoint _floatingLeftCentre;
    UIButton *_editButton, *_addButton, *_smallerButton, *_largerButton, *_deleteButton, *_undoButton, *_redoButton, *_cancelButton, *_doneButton;
    BOOL _editingControls;
    NSDictionary *_editOriginal, *_editActionStart;
    NSMutableArray<NSDictionary *> *_editUndo, *_editRedo;
    NSInteger _selectedCustom;
    int _editingControl;
    CGPoint _editLastPoint, _editRemainder;
    NSMutableDictionary<NSString *, NSNumber *> *_controlScales;
"""
    iface_decl = """
@interface DmGamepad (CustomTouch)
- (void)customTouchInitWithArrangement:(const char *)arrangement;
- (void)customTouchSetupUI;
- (void)saveCustomButtons;
- (NSDictionary *)touchPresetSnapshot;
- (void)saveTouchPresets;
- (void)updateActiveTouchPreset;
- (void)promptSaveTouchPreset;
- (void)selectTouchPreset:(NSString *)name;
- (void)confirmDeleteActiveTouchPreset;
- (BOOL)controlVisible:(int)control;
- (void)setControlVisible:(int)control visible:(BOOL)visible;
- (void)refreshTouchMenu;
- (void)ensureCustomButtonLayers;
- (void)beginTouchEditing;
- (NSDictionary *)touchEditSnapshot;
- (BOOL)touchEditSnapshot:(NSDictionary *)a equals:(NSDictionary *)b;
- (void)recordTouchEditFrom:(NSDictionary *)before;
- (void)applyTouchEditSnapshot:(NSDictionary *)snapshot;
- (void)undoTouchEdit;
- (void)redoTouchEdit;
- (void)cancelTouchEditing;
- (void)finishTouchEditing;
- (void)deleteSelectedCustom;
- (void)confirmResetTouchLayout;
- (void)resizeSelectedCustom:(CGFloat)delta;
- (NSString *)touchLayoutValue;
- (void)saveTouchLayout;
- (int)editControlAt:(CGPoint)p;
- (UIViewController *)presentationController;
- (void)promptForCustomButton;
- (void)showCustomButtonPicker:(NSString *)title mask:(uint64_t)mask;
- (void)setToggleMask:(unsigned)mask;
- (unsigned)toggleMask;
- (void)setToggle:(int)control on:(BOOL)on;
@end
"""
    reps = [
        ("#include <pthread.h>", "#include <pthread.h>\n#include <dlfcn.h>"),
        ("enum { C_NONE = 0, C_STICK, C_DPAD, C_FACE, C_BTN, C_GAME };",
         "enum { C_NONE = 0, C_STICK, C_DPAD, C_FACE, C_BTN, C_GAME, C_CUSTOM, C_EDIT_CUSTOM, C_LOOK };"),
        ("@end\n// The menu button:", "@end\nstatic void scaleGeoControl(DmPadGeo *g, int c, CGFloat scale);\n" + iface_decl + "\n// The menu button:"),
        ("UIHoverGestureRecognizer *_nmHover API_AVAILABLE(ios(13.4));\n}",
         "UIHoverGestureRecognizer *_nmHover API_AVAILABLE(ios(13.4));\n" + ivars + "\n}"),
        ("_optsPortrait.layout = &_arrangement;",
         b("_optsPortrait.layout = &_arrangement;\n        <<self customTouchInitWithArrangement:arrangement>>;")),
        (b("<<self loadLayoutMode>>;\n        <<self applyLayout>>;"),
         b("<<self loadLayoutMode>>;\n        <<self customTouchSetupUI>>;\n        <<self applyLayout>>;")),
        (b("for (int b = 0; b < B_N; b++) _key<<b>>.hidden = _tap || (fullOnly(b) && !_full);\n    _ring.hidden = _knob.hidden = _tap;"),
         b("for (int b = 0; b < B_N; b++) { int c = b <= B_Y ? DM_PAD_C_A + b : b >= B_LEFT ? DM_PAD_C_DPAD : lockedKey(b); _key<<b>>.hidden = _tap || (fullOnly(b) && !_full) || !<<self controlVisible:c>>; }\n    _ring.hidden = _knob.hidden = _tap || !<<self controlVisible:DM_PAD_C_STICK>> || (_floatingLeftStick && !_stick<<0>>);\n    for (NSUInteger i = 0; i < _customButtons.count; i++) { NSDictionary *button = _customButtons<<i>>; _customLayers<<i>>.hidden = <<button<<@\"enabled\">> respondsToSelector:@selector(boolValue)>> && !<<button<<@\"enabled\">> boolValue>>; }")),
        ("_geo = dm_pad_geo(b, i, _layout, _full, portraitOpts ? _optsPortrait : _opts);",
         b("_geo = dm_pad_geo(b, i, _layout, _full, portraitOpts ? _optsPortrait : _opts);\n        for (int c = 0; c < DM_PAD_C_N; c++) { CGFloat req = <<_controlScales<<@(dm_pad_control_names<<c>>)>> doubleValue>>; if (req <= 0) req = 1; DmPadGeo base = _geo; CGFloat chosen = req; for (;;) { _geo = base; scaleGeoControl(&_geo, c, chosen); if (dm_pad_control_fits(&_geo, _full, c) || fabs(chosen - 1.0) < 0.001) break; chosen = chosen > 1 ? fmax(1, chosen - 0.05) : fmin(1, chosen + 0.05); } }")),
        ("- (CGPoint)stickHome { return self.geo->stick; }",
         b("- (CGPoint)stickHome { return _floatingLeftStick && _stick<<0>> ? _floatingLeftCentre : self.geo->stick; }")),
        ("- (uint64_t)faceAt:(CGPoint)p",
         b("- (uint64_t)faceAt:(CGPoint)p { uint64_t m = 0; for (int b = B_A; b <= B_Y; b++) if (dist(p, <<self facePos:b>>) <= self.geo->faceKeyHitR<<b - B_A>>) m |= 1ull << b; return m; }\n- (uint64_t)origFaceAt:(CGPoint)p")),
        ("- (CGPoint)knobOffset:(int)i {   // knob offset from the stick centre (clamped to the stick radius)",
         b("- (CGPoint)knobOffset:(int)i {\n    if (i == 1 && _swipeLookEnabled) { CGFloat R = <<self stickR:1>>; return CGPointMake(_lookVector.x * R, _lookVector.y * R); }")),
        ("uint64_t btn = 0, dpad = 0;", "uint64_t btn = _latched, dpad = 0;"),
        ("if (c == C_BTN) btn |= 1ull << (v >> 8);",
         b("if (c == C_BTN) btn |= 1ull << (v >> 8);\n        else if (c == C_CUSTOM) { NSUInteger i = (NSUInteger)(v >> 8); if (i < _customButtons.count) btn |= <<_customButtons<<i>><<@\"buttons\">> unsignedLongLongValue>>; }")),
        (b("unsigned gripping = (_stick<<0>> ? 1u : 0) | (_stick<<1>> ? 2u : 0);"),
         b("unsigned gripping = (_stick<<0>> ? 1u : 0) | ((_stick<<1>> || _lookTouch) ? 2u : 0);")),
        (b("for (int b = B_A; b <= B_Y; b++) { CGPoint c = <<self facePos:b>>; setPath(_key<<b>>, circlePath(c, self.faceR)); placeLabel(_label<<b>>, c, 20 * u); }"),
         b("for (int b = B_A; b <= B_Y; b++) { int i = b - B_A; CGPoint c = <<self facePos:b>>; CGFloat r = self.geo->faceKeyR<<i>>; setPath(_key<<b>>, circlePath(c, r)); placeLabel(_label<<b>>, c, 20 * u * r / MAX(self.geo->faceR, 1)); }")),
        (b("CGPoint c = <<self clickCenter:b>>; setPath(_key<<b>>, circlePath(c, self.geo->clickR)); placeLabel(_label<<b>>, c, 13 * u);"),
         b("int ci = b == B_RS; CGPoint c = <<self clickCenter:b>>; CGFloat r = self.geo->clickSize<<ci>>; setPath(_key<<b>>, circlePath(c, r)); placeLabel(_label<<b>>, c, 13 * u * r / MAX(self.geo->clickR, 1));")),
        (b("<<self placeHint>>;"),
         b("""[CATransaction begin]; [CATransaction setDisableActions:YES];
    [CATransaction commit];
    CGRect touchArea = CGRectIsEmpty(_layout.controls) ? self.bounds : _layout.controls;\n    for (NSUInteger i = 0; i < _customButtons.count; i++) { NSDictionary *button = _customButtons<<i>>; CGFloat r = 21 * u * <<button<<@"size">> doubleValue>>; CGPoint c = CGPointMake(CGRectGetMinX(touchArea) + touchArea.size.width * <<button<<@"x">> doubleValue>>, CGRectGetMinY(touchArea) + touchArea.size.height * <<button<<@"y">> doubleValue>>); CAShapeLayer *s = _customLayers<<i>>; setPath(s, circlePath(c, r)); s.hidden = <<button<<@"enabled">> respondsToSelector:@selector(boolValue)>> && !<<button<<@"enabled">> boolValue>>; s.lineWidth = (_editingControls && _selectedCustom == (NSInteger)i) ? 3.0 : 1.5; CATextLayer *t = _customLabels<<i>>; t.delegate = (id<CALayerDelegate>)self; t.actions = @{@"position": NSNull.null, @"bounds": NSNull.null, @"fontSize": NSNull.null, @"contents": NSNull.null}; t.contentsScale = scale; t.string = button<<@"title">>; placeLabel(t, c, 14 * u * <<button<<@"size">> doubleValue>>); }\n    NSArray<UIButton *> *tools = @<<_addButton, _smallerButton, _largerButton, _deleteButton, _undoButton, _redoButton, _cancelButton, _doneButton>>; CGFloat gap = 4, centerX = CGRectGetMidX(touchArea), barY = CGRectGetMaxY(self.bounds) - MAX(self.safeAreaInsets.bottom, 8) - 40; CGFloat total = 0; for (UIButton *b in tools) total += (b == _cancelButton || b == _doneButton) ? 66 : 38; total += (tools.count - 1) * gap; CGFloat tx = centerX - total / 2; for (NSUInteger i = 0; i < tools.count; i++) { UIButton *b = tools<<i>>; CGFloat width = (b == _cancelButton || b == _doneButton) ? 66 : 38; b.frame = CGRectMake(tx, barY, width, 40); tx += width + gap; b.hidden = !_editingControls || _padOff || ((b == _smallerButton || b == _largerButton) && _selectedCustom < 0 && _editingControl < 0) || (b == _deleteButton && _selectedCustom < 0) || (b == _undoButton && !_editUndo.count) || (b == _redoButton && !_editRedo.count); }\n    <<self placeHint>>;""")),
        ("uint64_t all = _faceBits | _dpadBits | _btnBits;",
         b("uint64_t all = _faceBits | _dpadBits | _btnBits;\n    _ring.hidden = _knob.hidden = _tap || !<<self controlVisible:DM_PAD_C_STICK>> || (_floatingLeftStick && !_stick<<0>>);")),
        (b("void dm_pad_layout_set(int layout) { <<g_view setPadLayout:layout>>; }"),
         b("void dm_pad_layout_set(int layout) { <<g_view setPadLayout:layout>>; }\nbool dm_pad_toggle_offered(void) { return g_view && !dlsym(RTLD_DEFAULT, \"dm_shell_return_to_library\"); }\nbool dm_pad_toggles(int control) { return g_view && (<<g_view toggleMask>> & (1u << control)); }\nvoid dm_pad_toggle_set(int control, bool on) { <<g_view setToggle:control on:on>>; }"))
    ]
    for old, new in reps:
        assert old in txt, f"Pattern not found in DmGamepad.m: {old[:45]}"
        txt = txt.replace(old, new, 1)
    old_ctrl = b("if (dm_pad_hit(self.geo, _full, _layout.separated, _tap, !_stick<<0>>, p).kind != DM_PAD_HIT_NONE) return YES;   // the geometry touchesBegan hits with (DmPadGeometry.h)")
    new_ctrl = b("""DmPadHit hit = dm_pad_hit(self.geo, _full, _layout.separated, _tap, !_stick<<0>>, p);
    if (hit.kind == DM_PAD_HIT_KEY && <<self controlVisible:hit.key>>) return YES;
    if (hit.kind == DM_PAD_HIT_FACE && (<<self controlVisible:DM_PAD_C_A>> || <<self controlVisible:DM_PAD_C_B>> || <<self controlVisible:DM_PAD_C_X>> || <<self controlVisible:DM_PAD_C_Y>>)) return YES;
    if (hit.kind == DM_PAD_HIT_DPAD && <<self controlVisible:DM_PAD_C_DPAD>>) return YES;
    if (hit.kind == DM_PAD_HIT_STICK && <<self controlVisible:DM_PAD_C_STICK>>) return YES;
    for (NSDictionary *button in _customButtons) {
        if (<<button<<@"enabled">> respondsToSelector:@selector(boolValue)>> && !<<button<<@"enabled">> boolValue>>) continue;
        CGFloat r = 21 * self.u * <<button<<@"size">> doubleValue>>;
        CGPoint c = CGPointMake(CGRectGetMinX(_layout.controls) + _layout.controls.size.width * <<button<<@"x">> doubleValue>>, CGRectGetMinY(_layout.controls) + _layout.controls.size.height * <<button<<@"y">> doubleValue>>);
        if (dist(p, c) <= r * 1.35) return YES;
    }
    if (_floatingLeftStick && <<self controlVisible:DM_PAD_C_STICK>> && !CGRectIsEmpty(_layout.controls)) {
        CGRect zone = CGRectMake(CGRectGetMinX(_layout.controls), CGRectGetMinY(_layout.controls), _layout.controls.size.width * 0.55, _layout.controls.size.height);
        if (CGRectContainsPoint(zone, p)) return YES;
    }""")
    assert old_ctrl in txt, "controlAt not found"
    txt = txt.replace(old_ctrl, new_ctrl, 1)
    old_beg = b("""DmPadHit hit = dm_pad_hit(self.geo, _full, _layout.separated, _tap, !_stick<<0>>, p);   // the same geometry the controls are drawn with (the menu button took its own touches, menuTakes)
        if (hit.kind == DM_PAD_HIT_KEY) { <<_owner setObject:@(C_BTN | (uint64_t)lockedKey(hit.key) << 8) forKey:t>>; continue; }
        if (_tap) { game |= <<self gameBegin:t>>; continue; }
        int kind = hit.kind == DM_PAD_HIT_FACE ? C_FACE : hit.kind == DM_PAD_HIT_DPAD ? C_DPAD : hit.kind == DM_PAD_HIT_STICK ? C_STICK : C_NONE, idx = 0;
        if (kind == C_NONE && _full && !_stick<<1>> && <<self inRightArea:p>>) { kind = C_STICK; idx = 1; _rCentre = p; <<self hideHint>>; }   // the right stick: centred where the touch lands (the hint's job is done)
        if (kind == C_FACE) { <<_owner setObject:@(C_FACE) forKey:t>>; <<_faceOf setObject:@(<<self faceAt:p>>) forKey:t>>; }
        else if (kind == C_DPAD) <<_owner setObject:@(C_DPAD) forKey:t>>;
        else if (kind == C_STICK) { <<_owner setObject:@(C_STICK | (uint64_t)idx << 8) forKey:t>>; _stick<<idx>> = t; _stickNow<<idx>> = p; }
        else game |= <<self gameBegin:t>>;""")
    new_beg = b("""BOOL tookCustom = NO;
        if (_editingControls) {
            for (NSInteger i = (NSInteger)_customButtons.count - 1; i >= 0; i--) {
                NSDictionary *b = _customButtons<<(NSUInteger)i>>; CGFloat r = 21 * self.u * <<b<<@"size">> doubleValue>>;
                CGPoint c = CGPointMake(CGRectGetMinX(_layout.controls) + _layout.controls.size.width * <<b<<@"x">> doubleValue>>, CGRectGetMinY(_layout.controls) + _layout.controls.size.height * <<b<<@"y">> doubleValue>>);
                if (<<b<<@"enabled">> respondsToSelector:@selector(boolValue)>> && !<<b<<@"enabled">> boolValue>>) continue;
                if (dist(p, c) <= r * 1.6) { if (!_editActionStart) _editActionStart = <<self touchEditSnapshot>>; _selectedCustom = i; _editingControl = -1; _editLastPoint = p; _editRemainder = CGPointZero; <<_owner setObject:@(C_EDIT_CUSTOM | (uint64_t)i << 8) forKey:t>>; tookCustom = YES; <<self setNeedsLayout>>; break; }
            }
            if (tookCustom) continue;
            int control = <<self editControlAt:p>>;
            if (control >= 0) { if (!_editActionStart) _editActionStart = <<self touchEditSnapshot>>; _editingControl = control; _selectedCustom = -1; _editLastPoint = p; _editRemainder = CGPointZero; <<_owner setObject:@(C_EDIT_CUSTOM | ((uint64_t)control << 8) | (1ull << 40)) forKey:t>>; <<self setNeedsLayout>>; continue; }
            continue;
        }
        for (NSInteger i = (NSInteger)_customButtons.count - 1; i >= 0; i--) {
            NSDictionary *b = _customButtons<<(NSUInteger)i>>; CGFloat r = 21 * self.u * <<b<<@"size">> doubleValue>>;
            CGPoint c = CGPointMake(CGRectGetMinX(_layout.controls) + _layout.controls.size.width * <<b<<@"x">> doubleValue>>, CGRectGetMinY(_layout.controls) + _layout.controls.size.height * <<b<<@"y">> doubleValue>>);
            if (<<b<<@"enabled">> respondsToSelector:@selector(boolValue)>> && !<<b<<@"enabled">> boolValue>>) continue;
            if (dist(p, c) <= r * 1.35) { <<_owner setObject:@(C_CUSTOM | (uint64_t)i << 8) forKey:t>>; tookCustom = YES; break; }
        }
        if (tookCustom) continue;
        DmPadHit hit = dm_pad_hit(self.geo, _full, _layout.separated, _tap, !_stick<<0>>, p);
        if (hit.kind == DM_PAD_HIT_KEY && !<<self controlVisible:hit.key>>) hit.kind = DM_PAD_HIT_NONE;
        if (hit.kind == DM_PAD_HIT_STICK && !<<self controlVisible:DM_PAD_C_STICK>>) hit.kind = DM_PAD_HIT_NONE;
        if (hit.kind == DM_PAD_HIT_DPAD && !<<self controlVisible:DM_PAD_C_DPAD>>) hit.kind = DM_PAD_HIT_NONE;
        if (hit.kind == DM_PAD_HIT_KEY) {
            int key = lockedKey(hit.key);
            if (_toggle & (1ull << key)) { _latched ^= 1ull << key; <<_owner setObject:@(C_NONE) forKey:t>>; }
            else <<_owner setObject:@(C_BTN | (uint64_t)key << 8) forKey:t>>;
            continue;
        }
        if (_tap) { game |= <<self gameBegin:t>>; continue; }
        int kind = hit.kind == DM_PAD_HIT_FACE ? C_FACE : hit.kind == DM_PAD_HIT_DPAD ? C_DPAD : hit.kind == DM_PAD_HIT_STICK ? C_STICK : C_NONE, idx = 0;
        if (kind == C_NONE && _full && <<self inRightArea:p>>) {
            if (_swipeLookEnabled && !_lookTouch) { kind = C_LOOK; _lookTouch = t; _lookLast = p; _lookLastTime = t.timestamp; _lookVector = CGPointZero; _lookGen++; <<self hideHint>>; }
            else if (!_swipeLookEnabled && !_stick<<1>>) { kind = C_STICK; idx = 1; _rCentre = p; <<self hideHint>>; }
        }
        if (kind == C_FACE) { uint64_t keys = <<self faceAt:p>>;
            for (int b = B_A; b <= B_Y; b++) if (!<<self controlVisible:DM_PAD_C_A + (b - B_A)>>) keys &= ~(1ull << b);
            if (!keys) kind = C_NONE;
            _latched ^= keys & _toggle;
            if (kind == C_FACE) { <<_owner setObject:@(C_FACE) forKey:t>>; <<_faceOf setObject:@(keys & ~_toggle) forKey:t>>; }
        }
        if (kind == C_DPAD) <<_owner setObject:@(C_DPAD) forKey:t>>;
        else if (kind == C_STICK) { <<_owner setObject:@(C_STICK | (uint64_t)idx << 8) forKey:t>>; _stick<<idx>> = t; _stickNow<<idx>> = p; if (!idx && _floatingLeftStick) { _floatingLeftCentre = p; <<self setNeedsLayout>>; } }
        else if (kind == C_LOOK) <<_owner setObject:@(C_LOOK) forKey:t>>;
        else if (kind == C_NONE && _floatingLeftStick && !_tap && !_stick<<0>> && <<self controlVisible:DM_PAD_C_STICK>> && !CGRectIsEmpty(_layout.controls)) {
            CGRect zone = CGRectMake(CGRectGetMinX(_layout.controls), CGRectGetMinY(_layout.controls), _layout.controls.size.width * 0.55, _layout.controls.size.height);
            if (CGRectContainsPoint(zone, p)) { _stick<<0>> = t; _stickNow<<0>> = _floatingLeftCentre = p; <<_owner setObject:@(C_STICK) forKey:t>>; <<self setNeedsLayout>>; }
            else game |= <<self gameBegin:t>>;
        } else if (kind == C_NONE) game |= <<self gameBegin:t>>;""")
    assert old_beg in txt, "touchesBegan not found"
    txt = txt.replace(old_beg, new_beg, 1)
    old_mov = b("if (c == C_FACE) <<_faceOf setObject:@(<<self faceAt:p>>) forKey:t>>;")
    new_mov = b("""if (c == C_EDIT_CUSTOM) {
            CGPoint delta = CGPointMake(p.x - _editLastPoint.x, p.y - _editLastPoint.y); _editLastPoint = p;
            if (v & (1ull << 40)) {
                int control = (int)((v >> 8) & 0xff); int set = (_layout.separated ? DM_PAD_SET_2D_SPLIT : DM_PAD_SET_2D) + (_full ? 1 : 0);
                if (control < DM_PAD_C_N) {
                    CGFloat step = MAX(self.geo->faceR / 2, 1) / DM_PAD_OFFSET_SCALE; CGFloat dx = delta.x + _editRemainder.x, dy = delta.y + _editRemainder.y;
                    long sx = lrint(dx / step), sy = lrint(dy / step); _editRemainder = CGPointMake(dx - sx * step, dy - sy * step);
                    if (sx || sy) {
                        _arrangement.dx<<set>><<control>> = (int32_t)fmax(-DM_PAD_STEP_MAX, fmin(DM_PAD_STEP_MAX, _arrangement.dx<<set>><<control>> + sx));
                        _arrangement.dy<<set>><<control>> = (int32_t)fmax(-DM_PAD_STEP_MAX, fmin(DM_PAD_STEP_MAX, _arrangement.dy<<set>><<control>> + sy));
                        <<self saveTouchLayout>>;
                    }
                }
            } else {
                NSUInteger i = (NSUInteger)(v >> 8); if (i < _customButtons.count && _layout.controls.size.width > 0 && _layout.controls.size.height > 0) {
                    NSMutableDictionary *b = _customButtons<<i>>; b<<@"x">> = @(fmin(fmax(<<b<<@"x">> doubleValue>> + delta.x / _layout.controls.size.width, 0), 1)); b<<@"y">> = @(fmin(fmax(<<b<<@"y">> doubleValue>> + delta.y / _layout.controls.size.height, 0), 1)); <<self saveCustomButtons>>;
                }
            }
        }
        else if (c == C_FACE) <<_faceOf setObject:@(<<self faceAt:p>> & ~_toggle) forKey:t>>;
        else if (c == C_LOOK) {
            CGFloat dt = fmin(fmax(t.timestamp - _lookLastTime, 1.0 / 240.0), 0.1);
            CGFloat dx = p.x - _lookLast.x, dy = p.y - _lookLast.y;
            _lookLast = p; _lookLastTime = t.timestamp;
            CGFloat fullSpeed = 600 * MAX(self.u, 0.5);
            CGPoint target = CGPointMake(fmin(fmax(dx / (dt * fullSpeed) * _lookSensitivity, -1), 1), fmin(fmax(dy / (dt * fullSpeed) * _lookSensitivity, -1), 1));
            _lookVector = CGPointMake(_lookVector.x * 0.2 + target.x * 0.8, _lookVector.y * 0.2 + target.y * 0.8);
            unsigned gen = ++_lookGen; __weak DmGamepad *weakSelf = self;
            dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(60 * NSEC_PER_MSEC)), dispatch_get_main_queue(), ^{
                DmGamepad *s = weakSelf;
                if (s && s->_lookGen == gen && s->_lookTouch == t) { s->_lookVector = CGPointZero; <<s recompute>>; }
            });
        }""")
    assert old_mov in txt, "touchesMoved not found"
    txt = txt.replace(old_mov, new_mov, 1)
    old_end = b("""- (void)endTouches:(NSSet<UITouch *> *)ts tapped:(BOOL)ended {
    BOOL game = NO;
    for (UITouch *t in ts) {
        uint64_t v = <<_owner objectForKey:t>>.unsignedLongLongValue;
        if ((v & 0xff) == C_GAME && (v >> 8) < 16) { _game<<v >> 8>> = nil; game = YES; }
        <<_owner removeObjectForKey:t>>; <<_faceOf removeObjectForKey:t>>; for (int i = 0; i < 2; i++) if (t == _stick<<i>>) _stick<<i>> = nil;
    }""")
    new_end = b("""- (void)endTouches:(NSSet<UITouch *> *)ts tapped:(BOOL)ended {
    BOOL game = NO, endedEdit = NO;
    for (UITouch *t in ts) {
        uint64_t v = <<_owner objectForKey:t>>.unsignedLongLongValue;
        if ((v & 0xff) == C_EDIT_CUSTOM) endedEdit = YES;
        if ((v & 0xff) == C_GAME && (v >> 8) < 16) { _game<<v >> 8>> = nil; game = YES; }
        if (t == _lookTouch) { _lookTouch = nil; _lookVector = CGPointZero; _lookGen++; }
        <<_owner removeObjectForKey:t>>; <<_faceOf removeObjectForKey:t>>; for (int i = 0; i < 2; i++) if (t == _stick<<i>>) _stick<<i>> = nil;
    }
    if (endedEdit) {
        BOOL anotherEditTouch = NO;
        for (UITouch *remaining in _owner) if ((<<_owner objectForKey:remaining>>.unsignedLongLongValue & 0xff) == C_EDIT_CUSTOM) { anotherEditTouch = YES; break; }
        if (!anotherEditTouch) { <<self recordTouchEditFrom:_editActionStart>>; _editActionStart = nil; }
    }""")
    assert old_end in txt, "endTouches not found"
    txt = txt.replace(old_end, new_end, 1)
    txt = txt.replace(b("- (void)reset { <<_owner removeAllObjects>>;"),
                      b("- (void)reset { _latched = 0; _lookTouch = nil; _lookVector = CGPointZero; _lookGen++; <<_owner removeAllObjects>>;"), 1)
    txt += "\n" + mod_inc_path.read_text(encoding="utf-8-sig") + "\n"
    gp_path.write_text(txt, encoding="utf-8")
    print("  [OK] DmGamepad.m patched successfully (modular DmCustomTouch.inc integrated).")

def patch_win_builder(root_dir):
    for rel in ["_internal/nspb_qt/win/build_app.py", "nspb_qt/win/build_app.py"]:
        p = pathlib.Path(root_dir) / rel
        if not p.exists():
            continue
        btxt = p.read_text(encoding="utf-8")
        changed = False
        old_c1 = "if inputs and not first.startswith(f'# chain b-{v} inputs {inputs} '):"
        new_c1 = "if inputs and first != f'# chain b-{v} inputs {inputs}' and not first.startswith(f'# chain b-{v} inputs {inputs} '):"
        if old_c1 in btxt:
            btxt = btxt.replace(old_c1, new_c1, 1)
            changed = True
        old_ic = "    if icons:\n        p['CFBundleIcons'] ="
        new_ic = "    if icons:\n        p['CFBundleIconFiles'] = ['AppIcon60x60@2x.png', 'AppIcon76x76@2x~ipad.png']\n        p['CFBundleIcons'] ="
        if old_ic in btxt and "p['CFBundleIconFiles']" not in btxt:
            btxt = btxt.replace(old_ic, new_ic, 1)
            changed = True
        if changed:
            p.write_text(btxt, encoding="utf-8")
            print(f"  [OK] Applied Windows builder fixes (icons & shader header) to: {p}")


def main():
    ap = argparse.ArgumentParser(description="Apply Vietnamized NX2Apple Custom Touch & Combo Mod")
    ap.add_argument("--engine-dir", required=True, help="Path to NX2Apple engine dir (or root dir)")
    args = ap.parse_args()

    target = pathlib.Path(args.engine_dir).resolve()
    src_dir = find_sources(target)
    if not src_dir:
        print(f"[TOUCH-MOD][ERROR] Could not find DmGamepad.m under: {target}")
        sys.exit(1)

    print(f"[TOUCH-MOD] Applying Vietnamized Custom Touch & Combo Mod to: {src_dir}")
    patch_geometry(src_dir / "DmPadGeometry.h")
    gp_path = src_dir / "DmGamepad.m"
    tmp_inc = src_dir / "_DmCustomTouch_src.inc"
    tmp_inc.write_text(DM_CUSTOM_TOUCH_INC_M, encoding="utf-8")
    try:
        patch_gamepad(gp_path, tmp_inc)
    finally:
        if tmp_inc.exists():
            tmp_inc.unlink()
    print("[TOUCH-MOD] DONE! Vietnamized Custom Touch & Combo Mod applied cleanly.")


if __name__ == "__main__":
    main()