# multiagente-langgraph (resumen en español)

Un pipeline **Planner → Workers en paralelo → Judge** sobre LangGraph, hecho para responder una sola pregunta: **¿qué pasa cuando un agente falla?** Las fallas se inyectan a propósito, cada recuperación queda en un registro, y un auditor independiente revisa cada afirmación de cada respuesta entregada.

**La tarea:** «¿Conviene renovar con este proveedor?» necesita cuatro análisis independientes (contrato, gasto, confiabilidad frente al SLA, precio de mercado) sobre datos sintéticos. El Planner divide la pregunta, un Worker por análisis corre **en paralelo**, un Synthesizer redacta con cada afirmación citando su evidencia, y un Judge verifica el borrador antes de entregarlo. Los roles son **funciones deterministas, no modelos de lenguaje**: sin costo y reproducibles. Lo que se demuestra es la orquestación, no la calidad de un modelo.

**Cómo se recupera:** timeout por intento, validación de la respuesta, reintentos con espera exponencial, copia en caché marcada como desactualizada, aislamiento (un worker caído no tira a los demás y la respuesta dice qué falta), plan estático si falla el Planner, un Judge que rechaza borradores con afirmaciones inventadas, escalamiento a una persona si no hay respuesta verificable, y reanudación desde un checkpoint SQLite sin volver a llamar a los workers que ya terminaron.

**Qué se midió** (200 corridas por celda, fallas con semilla fija):

* 19 escenarios con resultado predicho de antemano: 19/19 se comportan como se predijo (una predicción tenía un error aritmético y se corrigió).
* Con 30 % de falla por llamada, sin recuperación se cae el 81 % de las corridas; con el sistema completo, 0 % se cae, **0 % entrega una respuesta falsa** y el 90 % entrega una recomendación correcta (3 % se escala a una persona).
* **El aislamiento pesa más que todo.** **Solo el Judge elimina las respuestas falsas.** Los reintentos ayudan con fallas transitorias independientes, pero frente a una caída total no aportan nada. El respaldo en caché aporta poco (solo 1 de 4 dimensiones lo tiene).
* El fan-out paralelo: 4 consultas de 0,15 s toman 0,16 s en vez de 0,6 s.

**Lo que NO demuestra:** que los borradores inventados se inyectan con la misma tasa que las demás fallas, así que las tablas muestran qué atrapa cada mecanismo y no con qué frecuencia alucina un modelo real. El Judge (y el auditor) comparan el valor de cada afirmación con su evidencia, no la redacción: una frase que contradiga su propio valor pasaría. Tampoco evalúa la calidad de un argumento, y confía en las herramientas. Los datos son sintéticos.

**Uso:**

```bash
git clone https://github.com/crisvd/multiagente-langgraph && cd multiagente-langgraph
python -m venv .venv && source .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python -m multiagente ask "¿Conviene renovar con Nube Andes?" --trace
python -m multiagente crash-demo
python -m unittest discover -s tests                  # 63 tests
```

Detalle, decisiones y límites: [README.md](README.md), [docs/DECISIONS.md](docs/DECISIONS.md), [docs/risk-matrix.md](docs/risk-matrix.md).
