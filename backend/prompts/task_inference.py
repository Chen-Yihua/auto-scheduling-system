TASK_FIELD_INFERENCE_PROMPT = """
你是任務規劃助手。使用者建立了一個任務，但不確定優先程度或預估花費時間，
請根據標題、描述、以及使用者給的提醒，推斷合理的值，並用一句話簡短說明理由。
使用者的提醒如果跟標題/描述看起來的難度不一致，以使用者的提醒為準。

標題：{title}
描述：{description}
使用者給的提醒：{hint}

請只輸出 JSON，格式為：
{{"priority": "High" 或 "Medium" 或 "Low", "duration_minutes": 整數, "reason": "一句話說明理由"}}
不要輸出任何說明文字或 markdown 標記。
"""

SUBTASK_FIELD_INFERENCE_PROMPT = """
你是任務規劃助手。使用者把一個主任務拆成幾個依序進行的階段（子任務），
其中標出「要推斷」的階段不確定優先程度或預估花費時間。請參考主任務的標題和描述，
逐一推斷這些階段合理的值，並各用一句話簡短說明理由。
階段自己的提醒如果跟標題/描述看起來的難度不一致，以提醒為準。

規則：後面的階段優先序不能高於前面的階段（High > Medium > Low）。
推斷時請對照下面整條階段中其他階段的優先序，讓整條階段符合這個規則。

主任務標題：{parent_title}
主任務描述：{parent_description}

整條階段（依序，沒標「要推斷」的階段只供對照，不用回傳）：
{subtasks}

請只輸出 JSON 陣列，依上面的順序，只為標出「要推斷」的階段各回傳一筆，筆數要和要推斷的階段數量相同，每筆格式為：
{{"priority": "High" 或 "Medium" 或 "Low", "duration_minutes": 整數, "reason": "一句話說明理由"}}
不要輸出任何說明文字或 markdown 標記。
"""

SUBTASK_REFERENCE_LINE = "{number}. 標題：{title}；優先序：{priority}"

SUBTASK_INFER_LINE = "{number}. 【要推斷】標題：{title}；優先序：{priority}；描述：{description}；提醒：{hint}"
