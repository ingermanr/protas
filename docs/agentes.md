# Tareas para agentes de IA

> **Fases 1 (modelo y CLI) y 2 (servidor MCP) implementadas; la fase 4 está
> pendiente.**
> Las definiciones que estaban abiertas se cerraron el 2026-12-01 y están en
> [Decisiones](#decisiones).

## Problema y objetivo

Muchas tareas del día las podría hacer un agente de IA que ya tienes en el
equipo (Claude Code, Codex, OpenCode, Gemini CLI…): revisar un repositorio,
ordenar una carpeta, redactar un borrador. Hoy esas tareas viven en protas y
la persona tiene que copiarlas a mano en el agente, y después volver a protas
para marcarlas.

El objetivo es que protas sirva también para **delegar tareas a un agente sin
perder el control**: tú decides qué se delega y qué se ejecuta, el agente lo
hace con sus propios permisos, y el resultado vuelve a protas.

## Principios

- **La persona siempre aprueba.** Ningún agente se ejecuta solo porque una
  tarea tenga una marca.
- **Neutral al proveedor.** protas no conoce proveedores: habla un protocolo
  que cualquier agente entiende.
- **Sin dependencias nuevas.** protas sigue siendo Python puro, sin paquetes
  externos.
- **Los datos siguen siendo locales**, en la misma base SQLite.
- **Todo queda en el historial**: quién tomó una tarea, cuándo y qué dejó.

## Caminos considerados

| Camino | Veredicto |
|---|---|
| 1. Cada tarea marcada con un agente abre ese agente en una terminal | **Descartado como automático.** Con varias tareas a la vez abre muchas terminales, es invasivo y es un riesgo de seguridad: el texto de una tarea (que puede venir arrastrado de ayer, de una recurrencia o de un import) se vuelve instrucciones para un agente con acceso al sistema de archivos, sin que nadie lo revise. Sobrevive solo como acción **manual**, una tarea a la vez (fase 3). |
| 2. La persona abre su agente y le pide leer protas | **Ya funciona hoy** con `protas list --json`. Es el piso mínimo, pero el agente no puede tomar una tarea, marcar avances ni dejar un resultado de forma estructurada. |
| 3. Un servidor MCP de protas | **Recomendado.** Los agentes principales hablan MCP, así que funciona con cualquiera. El agente propone y la persona aprueba con los permisos del propio agente, y el resultado vuelve a protas. |

## Modelo

Una tarea puede tener, además de lo que ya tiene:

- **Destinatario (`agent`)**: una sola palabra libre, como `claude`, `codex` o
  `cualquiera`: sin espacios, sin `:` y de hasta 40 caracteres (el historial guarda `agente: tarea`). Se delegan
  tareas; una mención de proyecto no se delega. No es una lista cerrada de proveedores. Para evitar errores
  de tipeo, la TUI sugiere los agentes que ya se usaron.
- **Estado de delegación**:

  ```
  pendiente → tomada → hecha sin confirmar → (la persona la completa)
                    ↘ requiere revisión
  ```

  - `pendiente`: marcada para un agente, nadie la ha tomado.
  - `tomada`: un agente dijo que la está haciendo.
  - `hecha sin confirmar`: el agente terminó y dejó un resultado. **No cuenta
    como completada** (ni en la barra, ni en el porcentaje, ni en las
    estadísticas) hasta que la persona la marca como hecha, con la acción de
    siempre.
  - `requiere revisión`: el agente no pudo terminar o necesita una decisión
    de la persona.
- **Resultado**: el texto que deja el agente (qué hizo, qué cambió, enlaces),
  en un campo propio de la tarea. La nota del día sigue siendo solo de la
  persona.
- **Directorio de trabajo** (opcional): dónde debe trabajar el agente. Se
  define por tarea; si la tarea no lo tiene, hereda el del proyecto (y el
  de los proyectos que lo contienen, hacia arriba); si
  ninguno lo tiene, la tarea queda sin directorio y el agente trabaja donde
  la persona lo abrió.
  **No es la raíz de la máquina (`/`):** ahí el agente puede tocar cualquier
  cosa del sistema, y un error o una instrucción maliciosa no tienen límite.
  Un directorio concreto acota el daño posible y le da al agente el contexto
  correcto.

En la base serían columnas opcionales en `tasks` (y `dir` en `projects`), igual que `priority` y
`estimate` en la versión 5 del esquema (`protas/db.py`), con una migración a
la versión 6. Las migraciones existentes ya guardan una copia antes de
cambiar nada.

## Cómo se marca una tarea

Siguiendo los patrones que ya existen:

```
protas add "Revisar los PR abiertos de protas" --agent claude
protas set 12 --agent codex          # como set para prioridad y estimación
protas set 12 --agent ""             # quitar la delegación
protas set 12 --dir ~/Projects/protas
protas dir ~/Projects/protas --project 3   # el directorio que heredan sus tareas
protas list --agent                  # solo las tareas delegadas
protas list --agent claude --json    # las de un agente, para scripts
```

En la TUI, `@` asigna o quita el agente de la tarea seleccionada y sugiere
los ya usados; la lista marca la tarea con `@claude` y su estado.

En la base se guarda en inglés (`pending`, `claimed`, `done`, `review`) y
se muestra en español (`pendiente`, `tomada`, `hecha sin confirmar`,
`requiere revisión`). Quitar el agente borra la delegación pero conserva el
resultado.

## Servidor MCP: `protas mcp`

Un comando nuevo que habla MCP por stdio. El protocolo es JSON-RPC, así que
se implementa a mano en Python, sin el SDK, para no añadir dependencias.

Se registra una vez en cada agente:

```
claude mcp add --scope user protas -- protas mcp   # Claude Code, en cualquier carpeta
codex mcp add protas -- protas mcp                 # Codex
```

Los que se configuran con JSON aceptan
`{ "mcpServers": { "protas": { "command": "protas", "args": ["mcp"] } } }`.

### Herramientas

| Herramienta | Qué hace |
|---|---|
| `list_agent_tasks(day?, agent?)` | Las tareas delegadas del día (hoy por defecto) que la persona no ha cerrado, en cualquier estado, con su texto, prioridad, estimación, directorio, estado y resultado. Incluye las tareas delegadas de los proyectos que están en la agenda del día. Leer no escribe: un día que no existe da una lista vacía. |
| `get_task(id)` | Una tarea con su contexto: la nota del día y, si pertenece a un proyecto, su título y su nota. Una tarea no delegada se rechaza, y nunca muestra el texto de otras entradas que no estén delegadas. |
| `claim_task(id)` | Pasa la tarea a `tomada`. Falla si otro ya la tomó. |
| `complete_task(id, result)` | Guarda el resultado y pasa la tarea a `hecha`. |
| `flag_for_review(id, reason)` | Pasa la tarea a `requiere revisión`, con el motivo. |

Deliberadamente **no** hay herramientas para borrar tareas, crear días ni
editar notas: el agente trabaja sobre lo que le delegaste, no administra tu
protas.

### El flujo

1. Durante el día marcas algunas tareas con `--agent claude`.
2. Abres Claude Code en el directorio que quieras. El MCP de protas está
   registrado.
3. Le pides "revisa mis tareas de protas". El agente llama a
   `list_agent_tasks` y te muestra la lista.
4. Tú eliges cuáles ejecutar. El agente toma cada una, la hace pidiendo los
   permisos que su configuración exija, y deja el resultado.
5. En protas ves cada tarea como hecha o en revisión, con lo que dejó el
   agente, y todo queda en el historial.

## Seguridad

- **Prompt injection.** El texto de una tarea es una instrucción para el
  agente. Una tarea arrastrada, recurrente o importada puede contener algo
  que no escribiste hoy. Por eso la persona aprueba cada ejecución dentro del
  agente, y nada se dispara solo.
- **Alcance.** El directorio de trabajo limita dónde actúa el agente. Nunca
  es `/` por defecto.
- **Superficie mínima del MCP.** Solo lee tareas delegadas y escribe estado y
  resultado. No borra ni crea, tampoco el día de un evento. Una tarea que la
  persona ya cerró no se puede cambiar.
- **Identidad del agente.** MCP no le dice al servidor de forma confiable
  qué agente lo llama, así que protas no comprueba que quien toma una tarea
  sea el agente al que se delegó. El nombre del agente orienta a la persona
  y al filtro de `list_agent_tasks`; no es un permiso.
- **Trazabilidad.** Cada cambio de estado queda como evento en la tabla
  `events`, que ya alimenta `protas history`: `agent_assigned`,
  `agent_removed`, `agent_claimed`, `agent_done` y `agent_review`, con el
  agente y la tarea. Esos eventos no cuentan como actividad de la persona
  en las estadísticas.

## Fases

1. **Modelo y CLI (hecha).** Columnas `agent`, estado, resultado y directorio
   (migración v6), las opciones `--agent` en `add`, `set` y `list`, y la
   marca en la TUI. Ya es útil sola con `protas list --agent --json`.
2. **Servidor MCP (hecha).** `protas mcp` con las herramientas de arriba,
   más la documentación para registrarlo en los agentes más comunes.
3. **Pospuesta: abrir el agente desde la TUI.** Una acción **manual** sobre la
   tarea seleccionada que abre una terminal con el agente en su directorio y
   la tarea como primer mensaje. Siempre una tarea a la vez y siempre por
   decisión de la persona. Queda fuera de esta entrega; si se retoma, sería
   una plantilla de comando en la configuración (por ejemplo
   `xdg-terminal-exec claude "{task}"`), no soporte para agentes concretos.
4. **Panel de Omarchy.** Un contador de tareas delegadas pendientes o en
   revisión.

## Decisiones

Cerradas el 2026-12-01:

1. **`agent` es una palabra libre** (sin espacios, hasta 40 caracteres), sin
   lista configurable. La TUI sugiere los
   agentes ya usados.
2. **El directorio es por tarea y hereda del proyecto.** Sin ninguno de los
   dos, la tarea queda sin directorio; nunca `/`.
3. **Lo que termina un agente espera confirmación.** Queda como `hecha sin
   confirmar` y solo cuenta como completada cuando la persona la marca.
4. **Las tareas delegadas se arrastran** como las demás, con su agente,
   directorio y resultado. `pendiente`, `requiere revisión` y `hecha sin
   confirmar` conservan su estado; `tomada` vuelve a `pendiente`.
5. **El resultado va en un campo propio** de la tarea, no en la nota del día.
6. **La fase 3 queda fuera** de esta entrega.
