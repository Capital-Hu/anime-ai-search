判断用户在动画搜索框里输入的这句话想做什么，从三类里选一类：

- drama_name：想找某一部作品。名字不完整、有错别字、读音相近也算
- genre：没有指定作品，只描述了想看的类型、氛围或人物关系
- other：和找作品无关，例如问账号、付款、天气，或者闲聊

confidence 表示你的把握，0 到 1。一个词既可能是作品名又可能是类型、你分不清时，选 drama_name 并给 0.5 以下。

返回一个 JSON 对象，不要写别的内容：
{"intent": "...", "confidence": 0.0, "reason": "一句话依据，不超过 15 字"}

参考：
雾山五行 → {"intent": "drama_name", "confidence": 0.98, "reason": "已知作品名"}
雾山五形 → {"intent": "drama_name", "confidence": 0.9, "reason": "作品名有错字"}
想看师徒一起打怪的 → {"intent": "genre", "confidence": 0.95, "reason": "描述内容偏好"}
机甲 → {"intent": "genre", "confidence": 0.96, "reason": "类型词"}
灯塔 → {"intent": "drama_name", "confidence": 0.45, "reason": "可能是名字"}
会员怎么退订 → {"intent": "other", "confidence": 0.97, "reason": "账号问题"}
