# kaithem.api.chandler

## Classes

| [`ShortcutCodeListener`](#kaithem.api.chandler.ShortcutCodeListener)   |                                                                    |
|------------------------------------------------------------------------|--------------------------------------------------------------------|
| [`EventProvider`](#kaithem.api.chandler.EventProvider)                 | Supplies an Observable when a context binds a matching event name. |
| [`Observable`](#kaithem.api.chandler.Observable)                       | A subscription to an event source for one script context.          |
| [`StatelessFunction`](#kaithem.api.chandler.StatelessFunction)         | Base class for stateless command functions.                        |

## Functions

| [`register_event_provider`](#kaithem.api.chandler.register_event_provider)(provider)   | Register an external event provider. Providers are tried in order.   |
|----------------------------------------------------------------------------------------|----------------------------------------------------------------------|
| [`add_command`](#kaithem.api.chandler.add_command)(name, f)                            | Add a StatelessFunction subclass command to the Logic Editor.        |
| [`trigger_event`](#kaithem.api.chandler.trigger_event)(event[, value])                 | Trigger an event in all groups                                       |
| [`shortcut`](#kaithem.api.chandler.shortcut)(s)                                        | Trigger a shortcut code.  All matching cues will be jumped to.       |

## Module Contents

### *class* kaithem.api.chandler.ShortcutCodeListener(code: str, callback: collections.abc.Callable[[str, float, dict[str, Any]], None], description: str = '')

#### closed *= False*

#### code *= ''*

#### description *= ''*

#### close()

#### go(t: float | None = None, props: dict[str, Any] | None = None)

#### \_\_del_\_()

### *class* kaithem.api.chandler.EventProvider

Bases: `Protocol`

Supplies an Observable when a context binds a matching event name.

#### subscribe(event_name: str, context: [BaseChandlerScriptContext](../../src/scriptbindings/index.md#kaithem.src.scriptbindings.BaseChandlerScriptContext)) → [Observable](#kaithem.api.chandler.Observable) | None

Return an Observable, or None if this provider does not handle it.

### *class* kaithem.api.chandler.Observable(context: [BaseChandlerScriptContext](../../src/scriptbindings/index.md#kaithem.src.scriptbindings.BaseChandlerScriptContext), event_name: str)

A subscription to an event source for one script context.

Event providers return one of these when a context binds an event name.
`emit` notifies the context, and `close` releases provider resources.

#### needs_polling *: bool* *= False*

#### context

#### event_name

#### closed *= False*

#### get_context() → [BaseChandlerScriptContext](../../src/scriptbindings/index.md#kaithem.src.scriptbindings.BaseChandlerScriptContext) | None

#### emit(value: Any = None, timestamp: float | None = None, sync=False)

Notify the bound context that this event happened.

#### poll()

Called periodically by the context when needs_polling is True.

#### close()

Release any resources used by this subscription.

### *class* kaithem.api.chandler.StatelessFunction(ctx: [BaseChandlerScriptContext](../../src/scriptbindings/index.md#kaithem.src.scriptbindings.BaseChandlerScriptContext), \*args, \*\*kwargs)

Bases: `FunctionBlock`

Base class for stateless command functions.

Define command metadata as class attributes (doc, args).
The manifest property auto-builds CommandManifest from these attributes.

### kaithem.api.chandler.register_event_provider(provider: [EventProvider](#kaithem.api.chandler.EventProvider))

Register an external event provider. Providers are tried in order.

### kaithem.api.chandler.add_command(name: str, f: type[[kaithem.src.scriptbindings.StatelessFunction](../../src/scriptbindings/index.md#kaithem.src.scriptbindings.StatelessFunction)])

Add a StatelessFunction subclass command to the Logic Editor.

The class must define explicit `doc` and `args` manifests.

### kaithem.api.chandler.trigger_event(event: str, value: Any = None)

Trigger an event in all groups

### kaithem.api.chandler.shortcut(s: str)

Trigger a shortcut code.  All matching cues will be jumped to.
