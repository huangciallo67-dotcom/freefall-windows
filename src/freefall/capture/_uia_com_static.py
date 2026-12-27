"""Static Windows UIAutomationClient 1.0 ABI, loaded only on the COM worker.

Slots follow UIAutomationCore.dll (944DE083-8FB8-45CF-BCB7-C477ACB2F897).
Interfaces used only as pointer arguments need forward declarations only.
"""
from functools import cache, partialmethod
from types import SimpleNamespace

TreeScope_Element = 1
UIA_RuntimeIdPropertyId = 30000
UIA_AutomationIdPropertyId = 30011
UIA_NamePropertyId = 30005
UIA_ControlTypePropertyId = 30003
UIA_BoundingRectanglePropertyId = 30001
UIA_IsEnabledPropertyId = 30010
UIA_IsOffscreenPropertyId = 30022
UIA_IsPasswordPropertyId = 30019
UIA_ProcessIdPropertyId = 30002
UIA_NativeWindowHandlePropertyId = 30020
UIA_HasKeyboardFocusPropertyId = 30008
UIA_IsKeyboardFocusablePropertyId = 30009
UIA_ClassNamePropertyId = 30012
UIA_FrameworkIdPropertyId = 30024
UIA_IsInvokePatternAvailablePropertyId = 30031
UIA_ValueValuePropertyId = 30045
UIA_ValueIsReadOnlyPropertyId = 30046

CONTROL_TYPE_NAMES = {
    50000: "Button",
    50001: "Calendar",
    50002: "CheckBox",
    50003: "ComboBox",
    50004: "Edit",
    50005: "Hyperlink",
    50006: "Image",
    50007: "ListItem",
    50008: "List",
    50009: "Menu",
    50010: "MenuBar",
    50011: "MenuItem",
    50012: "ProgressBar",
    50013: "RadioButton",
    50014: "ScrollBar",
    50015: "Slider",
    50016: "Spinner",
    50017: "StatusBar",
    50018: "Tab",
    50019: "TabItem",
    50020: "Text",
    50021: "ToolBar",
    50022: "ToolTip",
    50023: "Tree",
    50024: "TreeItem",
    50025: "Custom",
    50026: "Group",
    50027: "Thumb",
    50028: "DataGrid",
    50029: "DataItem",
    50030: "Document",
    50031: "SplitButton",
    50032: "Window",
    50033: "Pane",
    50034: "Header",
    50035: "HeaderItem",
    50036: "Table",
    50037: "TitleBar",
    50038: "Separator",
    50039: "SemanticZoom",
    50040: "AppBar",
}


@cache
def load_uia_static_bindings() -> SimpleNamespace:
    from ctypes import HRESULT, POINTER, WINFUNCTYPE, c_double, c_int, c_ulong, c_void_p
    from ctypes.wintypes import tagPOINT, tagRECT

    from comtypes import BSTR, COMMETHOD, GUID, IUnknown
    from comtypes.automation import IDispatch, VARIANT, _midlSAFEARRAY

    # Normal comtypes _methods_ assignment publishes each IID process-wide.
    # Bind these local classes directly using the exact COMMETHOD descriptors.
    def bind(interface, methods):
        type.__setattr__(interface, "_methods_", methods)
        offset = sum(len(base.__dict__.get("_methods_", ())) for base in interface.__mro__[1:])
        for slot, spec in enumerate(methods, offset):
            prototype = WINFUNCTYPE(spec.restype, *spec.argtypes)
            func = prototype(slot, spec.name, spec.paramflags, interface._iid_)
            if "propget" in spec.idlflags:
                setattr(interface, spec.name[5:], property(func))
            elif "propput" in spec.idlflags:
                name = spec.name[5:]
                setattr(interface, name, getattr(interface, name).setter(func))
            else:
                setattr(interface, spec.name, partialmethod(func))

    def arg(kind, name):
        return (["in"], kind, name)

    def ret(kind, name="retVal"):
        return (["out", "retval"], POINTER(kind), name)

    def out(kind, name):
        return (["out"], POINTER(kind), name)

    def method(name, *args):
        return COMMETHOD([], HRESULT, name, *args)

    def get(name, kind, param="retVal"):
        return COMMETHOD(["propget"], HRESULT, name, ret(kind, param))

    def put(name, kind, param):
        return COMMETHOD(["propput"], HRESULT, name, arg(kind, param))

    class IUIAutomationCondition(IUnknown):
        _iid_ = GUID("{352FFBA8-0973-437C-A61F-F64CAFD81DF9}")

    class IUIAutomationCacheRequest(IUnknown):
        _iid_ = GUID("{B32A92B5-BC25-4078-9C08-D7EE95C48E03}")

    class IUIAutomationElement(IUnknown):
        _iid_ = GUID("{D22108AA-8AC5-49A5-837B-37BBB3D7591E}")

    class IUIAutomationTreeWalker(IUnknown):
        _iid_ = GUID("{4042C624-389C-4AFC-A630-9DF854A541FC}")

    class IUIAutomation(IUnknown):
        _iid_ = GUID("{30CBE57D-D9D0-452A-AB13-7AC5AC4825EE}")

    class IUIAutomation2(IUIAutomation):
        _iid_ = GUID("{34723AFF-0C9D-49D0-9896-7AB52DF8CD8A}")

    class IAccessible(IDispatch):
        _iid_ = GUID("{618736E0-3C3D-11CF-810C-00AA00389B71}")

    class IUIAutomationElementArray(IUnknown):
        _iid_ = GUID("{14314595-B4BC-4055-95F2-58F2E42C9855}")

    class IUIAutomationEventHandler(IUnknown):
        _iid_ = GUID("{146C3C17-F12E-4E22-8C27-F894B9B79C69}")

    class IUIAutomationFocusChangedEventHandler(IUnknown):
        _iid_ = GUID("{C270F6B5-5C69-4290-9745-7A7F97169468}")

    class IUIAutomationPropertyChangedEventHandler(IUnknown):
        _iid_ = GUID("{40CD37D4-C756-4B0C-8C6F-BDDFEEB13B50}")

    class IUIAutomationProxyFactory(IUnknown):
        _iid_ = GUID("{85B94ECD-849D-42B6-B94D-D6DB23FDF5A4}")

    class IUIAutomationProxyFactoryEntry(IUnknown):
        _iid_ = GUID("{D50E472E-B64B-490C-BCA1-D30696F9F289}")

    class IUIAutomationProxyFactoryMapping(IUnknown):
        _iid_ = GUID("{09E31E18-872D-4873-93D1-1E541EC133FD}")

    class IUIAutomationStructureChangedEventHandler(IUnknown):
        _iid_ = GUID("{E81D1B4E-11C5-42F8-9754-E7036C79F054}")

    element = POINTER(IUIAutomationElement)
    condition = POINTER(IUIAutomationCondition)
    request = POINTER(IUIAutomationCacheRequest)
    elements = POINTER(IUIAutomationElementArray)
    walker = POINTER(IUIAutomationTreeWalker)
    integers = _midlSAFEARRAY(c_int)

    bind(IUIAutomationCondition, [])

    # Slots 3..11
    bind(IUIAutomationCacheRequest, [
        method("AddProperty", arg(c_int, "propertyId")),
        method("AddPattern", arg(c_int, "patternId")),
        method("Clone", ret(request, "clonedRequest")),
        get("TreeScope", c_int, "scope"),
        put("TreeScope", c_int, "scope"),
        get("TreeFilter", condition, "filter"),
        put("TreeFilter", condition, "filter"),
        get("AutomationElementMode", c_int, "mode"),
        put("AutomationElementMode", c_int, "mode"),
    ])

    # Slots 3..84
    bind(IUIAutomationElement, [
        method("SetFocus"),
        method("GetRuntimeId", ret(integers, "runtimeId")),
        method("FindFirst", arg(c_int, "scope"), arg(condition, "condition"), ret(element, "found")),
        method("FindAll", arg(c_int, "scope"), arg(condition, "condition"), ret(elements, "found")),
        method("FindFirstBuildCache",
            arg(c_int, "scope"),
            arg(condition, "condition"),
            arg(request, "cacheRequest"),
            ret(element, "found")),
        method("FindAllBuildCache",
            arg(c_int, "scope"),
            arg(condition, "condition"),
            arg(request, "cacheRequest"),
            ret(elements, "found")),
        method("BuildUpdatedCache", arg(request, "cacheRequest"), ret(element, "updatedElement")),
        method("GetCurrentPropertyValue", arg(c_int, "propertyId"), ret(VARIANT)),
        method("GetCurrentPropertyValueEx",
            arg(c_int, "propertyId"),
            arg(c_int, "ignoreDefaultValue"),
            ret(VARIANT)),
        method("GetCachedPropertyValue", arg(c_int, "propertyId"), ret(VARIANT)),
        method("GetCachedPropertyValueEx",
            arg(c_int, "propertyId"),
            arg(c_int, "ignoreDefaultValue"),
            ret(VARIANT)),
        method("GetCurrentPatternAs",
            arg(c_int, "patternId"),
            arg(POINTER(GUID), "riid"),
            ret(c_void_p, "patternObject")),
        method("GetCachedPatternAs",
            arg(c_int, "patternId"),
            arg(POINTER(GUID), "riid"),
            ret(c_void_p, "patternObject")),
        method("GetCurrentPattern", arg(c_int, "patternId"), ret(POINTER(IUnknown), "patternObject")),
        method("GetCachedPattern", arg(c_int, "patternId"), ret(POINTER(IUnknown), "patternObject")),
        method("GetCachedParent", ret(element, "parent")),
        method("GetCachedChildren", ret(elements, "children")),
        get("CurrentProcessId", c_int),
        get("CurrentControlType", c_int),
        get("CurrentLocalizedControlType", BSTR),
        get("CurrentName", BSTR),
        get("CurrentAcceleratorKey", BSTR),
        get("CurrentAccessKey", BSTR),
        get("CurrentHasKeyboardFocus", c_int),
        get("CurrentIsKeyboardFocusable", c_int),
        get("CurrentIsEnabled", c_int),
        get("CurrentAutomationId", BSTR),
        get("CurrentClassName", BSTR),
        get("CurrentHelpText", BSTR),
        get("CurrentCulture", c_int),
        get("CurrentIsControlElement", c_int),
        get("CurrentIsContentElement", c_int),
        get("CurrentIsPassword", c_int),
        get("CurrentNativeWindowHandle", c_void_p),
        get("CurrentItemType", BSTR),
        get("CurrentIsOffscreen", c_int),
        get("CurrentOrientation", c_int),
        get("CurrentFrameworkId", BSTR),
        get("CurrentIsRequiredForForm", c_int),
        get("CurrentItemStatus", BSTR),
        get("CurrentBoundingRectangle", tagRECT),
        get("CurrentLabeledBy", element),
        get("CurrentAriaRole", BSTR),
        get("CurrentAriaProperties", BSTR),
        get("CurrentIsDataValidForForm", c_int),
        get("CurrentControllerFor", elements),
        get("CurrentDescribedBy", elements),
        get("CurrentFlowsTo", elements),
        get("CurrentProviderDescription", BSTR),
        get("CachedProcessId", c_int),
        get("CachedControlType", c_int),
        get("CachedLocalizedControlType", BSTR),
        get("CachedName", BSTR),
        get("CachedAcceleratorKey", BSTR),
        get("CachedAccessKey", BSTR),
        get("CachedHasKeyboardFocus", c_int),
        get("CachedIsKeyboardFocusable", c_int),
        get("CachedIsEnabled", c_int),
        get("CachedAutomationId", BSTR),
        get("CachedClassName", BSTR),
        get("CachedHelpText", BSTR),
        get("CachedCulture", c_int),
        get("CachedIsControlElement", c_int),
        get("CachedIsContentElement", c_int),
        get("CachedIsPassword", c_int),
        get("CachedNativeWindowHandle", c_void_p),
        get("CachedItemType", BSTR),
        get("CachedIsOffscreen", c_int),
        get("CachedOrientation", c_int),
        get("CachedFrameworkId", BSTR),
        get("CachedIsRequiredForForm", c_int),
        get("CachedItemStatus", BSTR),
        get("CachedBoundingRectangle", tagRECT),
        get("CachedLabeledBy", element),
        get("CachedAriaRole", BSTR),
        get("CachedAriaProperties", BSTR),
        get("CachedIsDataValidForForm", c_int),
        get("CachedControllerFor", elements),
        get("CachedDescribedBy", elements),
        get("CachedFlowsTo", elements),
        get("CachedProviderDescription", BSTR),
        method("GetClickablePoint", out(tagPOINT, "clickable"), ret(c_int, "gotClickable")),
    ])

    # Slots 3..15
    bind(IUIAutomationTreeWalker, [
        method("GetParentElement", arg(element, "element"), ret(element, "parent")),
        method("GetFirstChildElement", arg(element, "element"), ret(element, "first")),
        method("GetLastChildElement", arg(element, "element"), ret(element, "last")),
        method("GetNextSiblingElement", arg(element, "element"), ret(element, "next")),
        method("GetPreviousSiblingElement", arg(element, "element"), ret(element, "previous")),
        method("NormalizeElement", arg(element, "element"), ret(element, "normalized")),
        method("GetParentElementBuildCache",
            arg(element, "element"),
            arg(request, "cacheRequest"),
            ret(element, "parent")),
        method("GetFirstChildElementBuildCache",
            arg(element, "element"),
            arg(request, "cacheRequest"),
            ret(element, "first")),
        method("GetLastChildElementBuildCache",
            arg(element, "element"),
            arg(request, "cacheRequest"),
            ret(element, "last")),
        method("GetNextSiblingElementBuildCache",
            arg(element, "element"),
            arg(request, "cacheRequest"),
            ret(element, "next")),
        method("GetPreviousSiblingElementBuildCache",
            arg(element, "element"),
            arg(request, "cacheRequest"),
            ret(element, "previous")),
        method("NormalizeElementBuildCache",
            arg(element, "element"),
            arg(request, "cacheRequest"),
            ret(element, "normalized")),
        get("condition", condition, "condition"),
    ])

    # Slots 3..57
    bind(IUIAutomation, [
        method("CompareElements", arg(element, "el1"), arg(element, "el2"), ret(c_int, "areSame")),
        method("CompareRuntimeIds",
            arg(integers, "runtimeId1"),
            arg(integers, "runtimeId2"),
            ret(c_int, "areSame")),
        method("GetRootElement", ret(element, "root")),
        method("ElementFromHandle", arg(c_void_p, "hwnd"), ret(element, "element")),
        method("ElementFromPoint", arg(tagPOINT, "pt"), ret(element, "element")),
        method("GetFocusedElement", ret(element, "element")),
        method("GetRootElementBuildCache", arg(request, "cacheRequest"), ret(element, "root")),
        method("ElementFromHandleBuildCache",
            arg(c_void_p, "hwnd"),
            arg(request, "cacheRequest"),
            ret(element, "element")),
        method("ElementFromPointBuildCache",
            arg(tagPOINT, "pt"),
            arg(request, "cacheRequest"),
            ret(element, "element")),
        method("GetFocusedElementBuildCache", arg(request, "cacheRequest"), ret(element, "element")),
        method("CreateTreeWalker", arg(condition, "pCondition"), ret(walker, "walker")),
        get("ControlViewWalker", walker, "walker"),
        get("ContentViewWalker", walker, "walker"),
        get("RawViewWalker", walker, "walker"),
        get("RawViewCondition", condition, "condition"),
        get("ControlViewCondition", condition, "condition"),
        get("ContentViewCondition", condition, "condition"),
        method("CreateCacheRequest", ret(request, "cacheRequest")),
        method("CreateTrueCondition", ret(condition, "newCondition")),
        method("CreateFalseCondition", ret(condition, "newCondition")),
        method("CreatePropertyCondition",
            arg(c_int, "propertyId"),
            arg(VARIANT, "value"),
            ret(condition, "newCondition")),
        method("CreatePropertyConditionEx",
            arg(c_int, "propertyId"),
            arg(VARIANT, "value"),
            arg(c_int, "flags"),
            ret(condition, "newCondition")),
        method("CreateAndCondition",
            arg(condition, "condition1"),
            arg(condition, "condition2"),
            ret(condition, "newCondition")),
        method("CreateAndConditionFromArray",
            arg(_midlSAFEARRAY(condition), "conditions"),
            ret(condition, "newCondition")),
        method("CreateAndConditionFromNativeArray",
            arg(POINTER(condition), "conditions"),
            arg(c_int, "conditionCount"),
            ret(condition, "newCondition")),
        method("CreateOrCondition",
            arg(condition, "condition1"),
            arg(condition, "condition2"),
            ret(condition, "newCondition")),
        method("CreateOrConditionFromArray",
            arg(_midlSAFEARRAY(condition), "conditions"),
            ret(condition, "newCondition")),
        method("CreateOrConditionFromNativeArray",
            arg(POINTER(condition), "conditions"),
            arg(c_int, "conditionCount"),
            ret(condition, "newCondition")),
        method("CreateNotCondition", arg(condition, "condition"), ret(condition, "newCondition")),
        method("AddAutomationEventHandler",
            arg(c_int, "eventId"),
            arg(element, "element"),
            arg(c_int, "scope"),
            arg(request, "cacheRequest"),
            arg(POINTER(IUIAutomationEventHandler), "handler")),
        method("RemoveAutomationEventHandler",
            arg(c_int, "eventId"),
            arg(element, "element"),
            arg(POINTER(IUIAutomationEventHandler), "handler")),
        method("AddPropertyChangedEventHandlerNativeArray",
            arg(element, "element"),
            arg(c_int, "scope"),
            arg(request, "cacheRequest"),
            arg(POINTER(IUIAutomationPropertyChangedEventHandler), "handler"),
            arg(POINTER(c_int), "propertyArray"),
            arg(c_int, "propertyCount")),
        method("AddPropertyChangedEventHandler",
            arg(element, "element"),
            arg(c_int, "scope"),
            arg(request, "cacheRequest"),
            arg(POINTER(IUIAutomationPropertyChangedEventHandler), "handler"),
            arg(integers, "propertyArray")),
        method("RemovePropertyChangedEventHandler",
            arg(element, "element"),
            arg(POINTER(IUIAutomationPropertyChangedEventHandler), "handler")),
        method("AddStructureChangedEventHandler",
            arg(element, "element"),
            arg(c_int, "scope"),
            arg(request, "cacheRequest"),
            arg(POINTER(IUIAutomationStructureChangedEventHandler), "handler")),
        method("RemoveStructureChangedEventHandler",
            arg(element, "element"),
            arg(POINTER(IUIAutomationStructureChangedEventHandler), "handler")),
        method("AddFocusChangedEventHandler",
            arg(request, "cacheRequest"),
            arg(POINTER(IUIAutomationFocusChangedEventHandler), "handler")),
        method("RemoveFocusChangedEventHandler", arg(POINTER(IUIAutomationFocusChangedEventHandler), "handler")),
        method("RemoveAllEventHandlers"),
        method("IntNativeArrayToSafeArray",
            arg(POINTER(c_int), "array"),
            arg(c_int, "arrayCount"),
            ret(integers, "safeArray")),
        method("IntSafeArrayToNativeArray",
            arg(integers, "intArray"),
            out(POINTER(c_int), "array"),
            ret(c_int, "arrayCount")),
        method("RectToVariant", arg(tagRECT, "rc"), ret(VARIANT, "var")),
        method("VariantToRect", arg(VARIANT, "var"), ret(tagRECT, "rc")),
        method("SafeArrayToRectNativeArray",
            arg(_midlSAFEARRAY(c_double), "rects"),
            out(POINTER(tagRECT), "rectArray"),
            ret(c_int, "rectArrayCount")),
        method("CreateProxyFactoryEntry",
            arg(POINTER(IUIAutomationProxyFactory), "factory"),
            ret(POINTER(IUIAutomationProxyFactoryEntry), "factoryEntry")),
        get("ProxyFactoryMapping", POINTER(IUIAutomationProxyFactoryMapping), "factoryMapping"),
        method("GetPropertyProgrammaticName", arg(c_int, "property"), ret(BSTR, "name")),
        method("GetPatternProgrammaticName", arg(c_int, "pattern"), ret(BSTR, "name")),
        method("PollForPotentialSupportedPatterns",
            arg(element, "pElement"),
            out(integers, "patternIds"),
            out(_midlSAFEARRAY(BSTR), "patternNames")),
        method("PollForPotentialSupportedProperties",
            arg(element, "pElement"),
            out(integers, "propertyIds"),
            out(_midlSAFEARRAY(BSTR), "propertyNames")),
        method("CheckNotSupported", arg(VARIANT, "value"), ret(c_int, "isNotSupported")),
        get("ReservedNotSupportedValue", POINTER(IUnknown), "notSupportedValue"),
        get("ReservedMixedAttributeValue", POINTER(IUnknown), "mixedAttributeValue"),
        method("ElementFromIAccessible",
            arg(POINTER(IAccessible), "accessible"),
            arg(c_int, "childId"),
            ret(element, "element")),
        method("ElementFromIAccessibleBuildCache",
            arg(POINTER(IAccessible), "accessible"),
            arg(c_int, "childId"),
            arg(request, "cacheRequest"),
            ret(element, "element")),
    ])

    # Slots 58..63
    bind(IUIAutomation2, [
        get("AutoSetFocus", c_int, "AutoSetFocus"),
        put("AutoSetFocus", c_int, "AutoSetFocus"),
        get("ConnectionTimeout", c_ulong, "timeout"),
        put("ConnectionTimeout", c_ulong, "timeout"),
        get("TransactionTimeout", c_ulong, "timeout"),
        put("TransactionTimeout", c_ulong, "timeout"),
    ])

    return SimpleNamespace(
        CLSID_CUIAutomation=GUID("{FF48DBA4-60EF-4201-AA87-54103EEF594E}"),
        CLSID_CUIAutomation8=GUID("{E22AD333-B25F-460C-83D0-0581107395C9}"),
        IUIAutomationCondition=IUIAutomationCondition,
        IUIAutomationCacheRequest=IUIAutomationCacheRequest,
        IUIAutomationElement=IUIAutomationElement,
        IUIAutomationTreeWalker=IUIAutomationTreeWalker,
        IUIAutomation=IUIAutomation,
        IUIAutomation2=IUIAutomation2,
    )
