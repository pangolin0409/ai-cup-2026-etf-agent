"""
D-Plan 每日繳交 JSON（official_doc/D-Plan_撰寫指南_v4.3.md、schema 4.3）。

引用鏈：sources → observations → market_view／inferences → decisions → orders。
不重寫 Agent 決策，只從 final_state 機械式組出；數字來自程式，LLM 只寫說明。

模組：evidence（來源、觀察）、reasoning（大盤研判、個股推論）、orders（決策、委託）、
validation（送出前驗證）、builder（組裝、寫檔）；common 放共用常數與時間格式。
LLM 寫說明：inference_narrator（個股）、market_view_narrator（大盤）、narration_review（共用審查流程）。
"""
