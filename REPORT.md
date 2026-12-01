# Báo cáo Lab Day 17 — Agent Knowledge Base

**Họ tên:** Nguyễn Đình Quang · **MSSV:** 2A202603620 · **Provider / model:** `LLM_PROVIDER=openai`, `MODEL_STRONG=gpt-4.1-mini`, `MODEL_FAST=gpt-4.1-mini`

> Môi trường Windows: cần `PYTHONUTF8=1` (nếu không, đọc `questions.json` bị lỗi cp1252) và phải sửa bug slug ở `kb/crawl.py:189` (tách theo `/` nên trên Windows slug thành cả đường dẫn, mọi gold page không khớp). Đã sửa trong commit riêng `fix(crawl)`.

## 0. Đọc repo

1. **Công bằng:** mọi hệ thống đều gọi chung `llm.chat()` với cùng client, cùng model, cùng `max_tokens`; chỉ *context* là khác. Cache được khoá theo hash `(model, system, prompt, max_tokens)`. Khi cache hit, hệ thống vẫn cộng token và latency gốc, nên chạy lại không làm số liệu "rẻ đi". **Token song song:** mỗi thread có `Usage` riêng (`threading.local`). `llm.imap/pmap` reset counter trong worker, xong thì `_merge` vào counter của thread cha (có `_lock`). Benchmark reset usage ở mỗi câu.
2. **Metadata trang:** `url, title, section, prev, next, links, symbols` + `markdown`.
   - `prev/next` → cạnh `NEXT` (Part 5).
   - `links` → cạnh `LINKS_TO` (Part 5) và tool `follow_links` (Part 3).
   - `symbols` → cạnh `MENTIONS`/`MEMBER_OF` (Part 5) và seed của GraphRAG (Part 6).
   - `section` → `find_near_duplicates` chỉ so các trang khác section (Part 4) và cạnh `IN_SECTION`.
3. **Loại câu:** single_hop 13, multi_hop 4, cross_component 3, aggregation 2, unanswerable 2, conflict 1 (9/25 câu có ≥ 2 gold page). **Dự đoán** flat sẽ thua ở multi_hop, cross_component, conflict (q11) và aggregation.

## 1. Khám phá corpus

| Section | Số trang | Section | Số trang |
|---|---|---|---|
| timeline-js | 24 | best-practices | 7 |
| timeline-react | 21 | integrations | 6 |
| examples | 13 | about | 5 |
| features | 12 | graph-nexus | 3 |
| installing | 10 | site | 1 |
| basics | 8 | **Tổng** | **110 trang, 443.612 ký tự (~110K token)** |

**Dài nhất:** `graph-nexus-timeline-js-api` (41.246 ký tự). **Ngắn nhất:** `examples-teammessages` (105 ký tự), dài nhất gấp ~390 lần. **Gần trùng** (Jaccard ≥ 0.6): 19 cặp, trong đó 16 cặp khác section (timeline-js ↔ timeline-react, `handling-time` đạt 0.99). **Top symbol:** `Chart.load` (12 trang), `Chart.layout` (10), `Chart.foreground` (8).

**Nhận xét:**
- Bản js và bản react gần như trùng nhau (45/110 trang), nên chúng chiếm slot top-k; lấy nhầm bản react thay cho bản js gold thì recall "trượt".
- Độ dài lệch mạnh: trang API dài sinh rất nhiều chunk, còn các trang `examples-*` gần như rỗng.
- Thông tin về một API rải trên nhiều trang (`Chart.load`: 12 trang), và 9/25 câu cần ≥ 2 trang.
- Corpus có mâu thuẫn thật: chuyện PDF export có cần thư viện ngoài hay không nằm ở 3 trang.

## 2. Chunking, BM25, flat RAG

Số chunk: `fixed` 499 (1.200 ký tự), `heading` 808 (trung vị 387). Recall@6 trung bình trên 23 câu có gold: fixed **0.920**, heading **0.935**, heading bỏ breadcrumb 0.935, heading + tokenizer thô 0.957. Bảng dưới gồm q01 (ví dụ minh hoạ) và các câu có recall < 1:

| Câu hỏi | Gold page | `fixed` top-6 có gold? | `heading` top-6 có gold? |
|---|---|---|---|
| q01 single_hop | integrations-webgl | Có (3/6 slot là mảnh cắt ngang cùng trang) | Có, top-1 đúng section "How to check… WebGL" |
| q09 cross_component | 2 trang | 1/2 | 1/2 |
| q10 cross_component | features-3d-view, basics-map-mode | 1/2 | 1/2 (thành 2/2 với tokenizer thô) |
| q11 conflict | pdf-export, third-party-libraries, about-security | 2/3 | **3/3** |
| q18 multi_hop | deprecation-process, installing-upgrading | 1/2 | 1/2 |

**Breadcrumb:** recall@6 ở mức trang không đổi. Lợi ích của breadcrumb nằm ở chỗ khác: chunk tự giải thích được ngữ cảnh (q01: chunk heading mang breadcrumb `WebGL > How to check…`, chunk fixed chỉ có "WebGL"), nên xếp hạng trong trang tốt hơn và generator đọc dễ hơn.

**Tokenizer tách camelCase/dotted:** `setMapMode` được tách thành `set map mode setmapmode`, nên câu hỏi gõ "map mode" vẫn khớp được tên API. Tuy vậy, trên bộ câu hỏi viết bằng ngôn ngữ tự nhiên này, tokenizer thô lại nhỉnh hơn ở q10, vì các token phụ (`web`, `gl`…) gây nhiễu.

Chênh lệch fixed vs heading chỉ đến từ 1 câu (≈ 4,3 điểm %), chưa đủ để kết luận mạnh.

## 3. Agentic loop

| Câu | Số bước | Chuỗi hành động | Dừng vì |
|---|---|---|---|
| q01 (dừng ngay bước 1) | 1 | answer | judge: sufficient |
| (phải `follow_links`) | — | **Không câu nào dùng `follow_links`/`open_page`.** q06, q10, q17, q18, q23 đều dừng ở bước 1 | search ban đầu (k=4) đã gom đủ |
| q24 | 3 | search → search (diễn đạt lại) → search (diễn đạt lại) | kẹt: bước 3 không thêm trang mới, sufficient=False |
| q25 | 2 | search("install Nexus in Svelte") lặp **nguyên văn** 2 lần | kẹt: không thêm trang mới |

Judge vi phạm quy tắc "never repeat a previous action" (q25 lặp nguyên văn, q24 lách bằng cách diễn đạt lại). Điều kiện dừng "kẹt" (dedupe theo id) bắt được cả hai trường hợp. Judge còn chấm q18 là sufficient dù thiếu ý "major ~1 lần/năm".

**Chi phí so với flat (7 câu):** agentic dùng 13.800 token, flat dùng 6.578 (**×2,1**). Agentic tốn 2–4 lời gọi mỗi câu, flat chỉ 1. Ở câu trả lời được, agentic tốn ×1,1–2. Đắt nhất là câu không có đáp án: q24 tốn ×4,4 token. Trên toàn benchmark, agentic dùng 2,1 lời gọi/câu và 1,6× token so với flat.

## 4. Compiled wiki

- **Dòng `CONFLICT:` tìm được (build 1):** *"CONFLICT: PDF export requires no additional libraries as its writer is built into Nexus [pdf-export] vs. PDF export uses PDFKit and optionally SVG-to-PDFKit [third-party-libraries]"*.
  - **Kiểm tra trên trang gốc:** đây là mâu thuẫn **thật**. `pdf-export` ghi "None. The PDF writer is built into Nexus…", còn `third-party-libraries` ghi "PDF export uses PDFKit…". Tuy vậy wiki chỉ nêu 2/3 nguồn: nó bỏ sót `about-security` ("requires importing PDFKit…").
  - **Build 2 (bản cuối) mất hẳn mâu thuẫn này.** `export.md` gộp hai nguồn trái nhau thành một câu ("built into the SDK… uses PDFKit") và ghi Conflicts: "None found". Trong 4 dòng mà lint đếm là conflict, không dòng nào đúng: 1 dòng dương tính giả về Leaflet/map mode, 3 dòng chỉ chứa chữ "conflict". → Bước compile không ổn định giữa các lần chạy, và `conflict_lines` không đáng tin.
- **Chi phí index wiki:** **132 lời gọi** (110 notes + 22 compile), **196.505 token vào / 48.318 token ra**, $0.1559.

## 5. Knowledge graph

Graph đầy đủ: **1.409 node, 4.211 cạnh**. Chi phí: 110 lời gọi, 116.801 token vào / 72.835 token ra, $0.1633.

| Loại node | Số lượng | Lớp | Quan hệ | Số cạnh | Lớp |
|---|---|---|---|---|---|
| Feature | 302 | llm | MENTIONS / LINKS_TO / MEMBER_OF | 434 / 347 / 256 | deterministic |
| Symbol | 266 | deterministic | IN_SECTION / NEXT | 110 / 95 | deterministic |
| Option | 248 | llm | CONFIGURED_BY / REQUIRES / PART_OF | 366 / 198 / 180 | llm |
| Value | 188 | llm | DEFAULT_IS / IGNORES / ALTERNATIVE_TO | 143 / 51 / 45 | llm |
| Page | 110 | deterministic | INCOMPATIBLE_WITH / REPLACED_BY | 21 / 20 | llm |
| Method / Library / Event / Component / Mode | 84 / 52 / 48 / 48 / 41 | llm | MENTIONED_IN | 1.395 | derived |
| Section / Object | 11 / 11 | deterministic | RELATED | 550 | derived |

Tổng cạnh theo lớp: deterministic 1.242 · llm 1.024 · derived 1.945.

- **Tỉ lệ triple bị loại:** 27/1.051 (2,6%). Trong đó **sai ontology 2,0%** (21) và **sai evidence 0,6%** (6). Bộ lọc khá lỏng: 41% triple được nhận có evidence không phải chuỗi con chính xác của trang (qua được nhờ ngưỡng ≥ 70% từ trùng), và có 2 self-loop lọt qua.
- **3 triple hữu ích nhất:**
  1. `view3d -INCOMPATIBLE_WITH-> map mode` ("Map mode is always 2D…"): trả lời thẳng q10.
  2. `PDF export -REQUIRES-> PDFKit` [third-party-libraries] và `Nexus -REQUIRES-> PDFKit` [about-security]: giữ được phía "cần thư viện" của mâu thuẫn PDF mà wiki đã làm mất, gồm cả trang about-security.
  3. `map mode -REQUIRES-> Leaflet.js` [basics-map-mode].
- **1 triple sai lọt lưới:** `Size by -CONFIGURED_BY-> PageRank` (cùng Degree, Closeness…) lấy từ `examples-centrality`, với evidence là dòng nhãn menu UI "Size by: Same Degree Closeness…".
  - Quan hệ này vô nghĩa và ngược chiều: PageRank là một *giá trị* của "Size by".
  - **Lọt vì** relation nằm trong ontology và evidence khớp từ ≥ 70%. Bộ lọc chỉ kiểm "trích dẫn có trên trang", không kiểm "trích dẫn có chứng minh được quan hệ".
- **Giới hạn khác:**
  - Ontology không có quan hệ phủ định, nên phía "không cần thư viện" bị mã hoá gượng thành `DEFAULT_IS built-in PDF writer`.
  - Entity resolution kém: 70% tên entity chỉ xuất hiện 1 lần; có các cặp trùng nghĩa khác tên như `Leaflet`/`Leaflet.js`, `3d view`/`view3d`.

## 6. GraphRAG

Thiết kế:
- **Seed:** khớp nhãn entity/symbol, ưu tiên nhãn dài; bỏ các tên sản phẩm chung (nexus, chart…); thêm 3 trang BM25.
- **Mở rộng:** BFS 2 hop; node có bậc > 40 (hub) được thăm nhưng không mở rộng tiếp.
- **Context:** top 40 fact, mỗi fact có [slug] + evidence, kèm 6 trang mỗi trang một chunk BM25.

- **q11:** subgraph có 146 node / 275 cạnh, chứa đủ **3/3 gold** (`pdf-export`, `third-party-libraries`, `about-security`) cùng `basics-architecture`. Context có **cả hai phía**, mỗi phía kèm evidence: `PDF export -DEFAULT_IS-> built-in PDF writer` và `PDF export / Nexus -REQUIRES-> PDFKit`.
  - Top-6 của flat cũng có 3/3 gold, nhưng câu trả lời của flat chọn phía "requires" và không nhắc trang pdf-export.
  - Graph nêu cả hai phía nhưng ghép thành một câu tự mâu thuẫn ("Although… built in…, these libraries are required") mà không gọi tên là mâu thuẫn.
  - → **Cùng recall nhưng câu trả lời khác nhau.** Cách trình bày context mới quyết định chất lượng.
  - Graph có điểm yếu riêng ở q18: seed thất bại (không entity nào khớp "deprecated"), nên mất cả 2 gold page (recall 0/2, trong khi flat được 1/2).
- **Bỏ hub cut-off:** subgraph phình 2–3× (q11: 146 → 280 node, 275 → 598 cạnh; q10: 313 → 672 node, 565 → 1.588 cạnh). Nhưng context vẫn bị chặn ở top-40 fact / 6 trang, nên prompt **y hệt** và câu trả lời ở q11 và q10 **không đổi**. Hub cut-off ở đây chủ yếu giảm chi phí tính toán và nhiễu tiềm năng.

## 7. Benchmark

`python -m kb.benchmark`: 6 hệ thống × 25 câu = 150 lượt, 0 lỗi. Generator = judge = gpt-4.1-mini; cost không gồm chi phí judge.

| system | accuracy | gold-page recall | latency (s) | LLM calls | tokens in / out | cost / q (USD) | errors |
|---|---|---|---|---|---|---|---|
| closed_book | 42% | 0% | 1.49 | 1.0 | 52 / 50 | 0.0001 | 0 |
| flat | 96% | 93% | 1.89 | 1.0 | 1000 / 90 | 0.0005 | 0 |
| agentic | 96% | 92% | 3.64 | 2.1 | 1672 / 124 | 0.0009 | 0 |
| wiki | 86% | 94% | 1.82 | 1.0 | 1625 / 93 | 0.0008 | 0 |
| graph | 94% | 94% | 1.98 | 1.0 | 2677 / 89 | 0.0012 | 0 |
| hybrid | **98%** | **98%** | 1.77 | 1.0 | 2774 / 88 | 0.0012 | 0 |

**1. Hệ thống thắng theo loại câu:**
- **single_hop, cross_component, unanswerable:** flat = agentic = graph = hybrid = 100%. Wiki thua ở single_hop (85%) vì bước compile nén chi tiết API: q22 bị 0 điểm dù recall = 1.
- **multi_hop:** flat, agentic, hybrid đạt 100%. Graph 88% (q18 seed thất bại; hybrid được BM25 bù lại), wiki 88% (q23 bịa 'concentric').
- **conflict (q11):** wiki và hybrid đạt 1.0. Hybrid chấm đúng: nêu hai phía với hai nguồn, nối bằng "However". Điểm 1.0 của wiki thì đáng ngờ (xem mục 4 bên dưới).
- **aggregation:** wiki thắng q07 vì bài wiki gom các centrality vào một chỗ, nhưng lại thua q21.
- **So với dự đoán ở mục 0:** gộp nhóm "khó" (multi_hop + cross_component + conflict, n=8), flat đạt 94%, graph 88%, hybrid 100%. Flat **không** thua như dự đoán, vì corpus nhỏ và câu hỏi có từ khoá rõ. Agentic giống flat đến từng câu.

**2. Recall có giải thích được accuracy không? → Không.**
- Với flat: accuracy là 95% ở các câu recall = 1 (n=20), nhưng 100% ở các câu recall < 1 (n=3).
- **Recall cao mà vẫn sai:** q11 (flat và graph cùng 3/3 gold, chỉ được 0.5); q07 (flat, agentic, graph, hybrid đều recall 1 nhưng chỉ 0.5; riêng wiki được 1.0); wiki q22 (recall 1, điểm 0).
- **Recall thấp mà vẫn đúng:** q09 và q10 (flat, agentic chỉ 1/2 gold); ở q10, riêng trang 3d-view đã đủ để trả lời.

**3. Điểm hoà vốn:** N = chi_phí_index / (cost_q(baseline) − cost_q(hệ thống)), chỉ có nghĩa khi mẫu số > 0.
- Cost/câu đo được: flat $0.00055, agentic $0.00087, wiki $0.00080, graph $0.00121, hybrid $0.00125.
- Context của wiki và graph dài hơn flat 1,6–2,8×, nên **cả wiki lẫn graph đều đắt hơn flat ở mỗi câu → không bao giờ hoà vốn so với flat**.
- So với agentic, wiki rẻ hơn $0.00007/câu → hoà vốn sau ≈ $0.1559 / 0.00007 ≈ **2.279 câu**. Graph và hybrid vẫn đắt hơn agentic, nên không hoà vốn.
- Để hình dung quy mô: một lần index (~$0.16) ≈ chi phí của ~290 câu flat.

**4. Kiểm tra tay 5 lần chấm — đồng ý 3/5:**
- **Đồng ý:** graph q11 = 0.5 (nêu hai phía nhưng không gọi tên mâu thuẫn); graph q08 = 1.0; hybrid q17 = 1.0.
- **Không đồng ý:**
  - wiki q11 = 1.0: câu trả lời hoà giải bằng thông tin bịa ("uses these libraries internally") và không nói tài liệu mâu thuẫn; judge bị chữ "However" đánh lừa. Đúng ra là 0.5.
  - flat q18 = 1.0: lý do của judge nói câu trả lời có ý "major ~1 lần/năm", nhưng câu trả lời không hề có ý đó. Đúng ra là 0.5.
- Cả hai lỗi đều **dễ dãi**. Nếu sửa: wiki 86% → 84%, flat 96% → 94%.
- Ngoài mẫu còn thấy judge **khắt khe** sai: wiki q08 = 0.5 vì "thêm thông tin" về cảnh báo Leaflet 1.3.4–1.9.0, nhưng thông tin đó đúng (basics-map-mode dòng 38–39). → Judge sai theo cả hai chiều.
- **Thiên lệch có thể có:** self-preference khi judge cùng model với generator, ưa câu trả lời dài/tự tin có trích dẫn, và dễ chấm "đã nêu mâu thuẫn" chỉ vì có từ nối "However". **Cách giảm:** dùng judge thuộc họ model khác, chấm rubric theo từng ý của expected, và đo Cohen's κ với chấm tay.

**Giới hạn của kết quả:**
- **Cỡ mẫu nhỏ:** 25 câu, 1 câu = 4 điểm %; conflict chỉ có n=1, aggregation n=2.
- **Khoảng tin cậy:** bootstrap 95% CI ghép cặp cho thấy chỉ chênh lệch flat − closed_book là có ý nghĩa (+54 điểm, CI [+40, +68]). Các chênh lệch còn lại đều chứa 0: hybrid − flat +2 [0, +6], graph − flat −2 [−6, 0], wiki − flat −10 [−22, +2].
- **Một lần chạy:** compile wiki không ổn định giữa các lần build.
- **Judge** cùng model với generator và dễ dãi (sai 2/5 ở mẫu kiểm tra tay).
- **Giá token là giá thật**, nhưng fast = strong; latency là latency gốc được phát lại từ cache.

## 8. Khuyến nghị

> *"Với một bộ tài liệu SDK thật của công ty, tôi sẽ chọn **flat RAG (heading chunking + BM25) làm nền**, rồi thêm lớp fact có evidence từ graph theo kiểu **hybrid** cho những câu chạm tới mâu thuẫn hoặc nhiều thành phần."*

Lý do:
- Flat đạt 96% với chi phí thấp nhất trong các hệ thống có retrieval ($0.00055/câu) và không cần index. Chỉ riêng việc có retrieval đã mang lại khác biệt có ý nghĩa thống kê (+54 điểm so với closed_book).
- Hybrid cao nhất (98%) và là hệ thống duy nhất xử lý q11 đúng cách, nhờ đặt fact có evidence của cả hai phía cạnh chunk BM25. Tuy vậy, mức +2 điểm chỉ là 1 câu, nằm trong nhiễu, trong khi giá mỗi câu gấp ~2,3× flat cộng $0.16 tiền index. Vì vậy chỉ nên bật hybrid khi tài liệu thật sự có nhiều mâu thuẫn hoặc phiên bản chồng chéo.
- Tôi sẽ **không** dùng compiled wiki làm nguồn trả lời chính: nó làm mất chi tiết API (q22 = 0) và "hoà giải" mâu thuẫn một cách im lặng (q11), đúng loại lỗi nguy hiểm nhất với tài liệu SDK.
- Tôi cũng không dùng agentic trên corpus cỡ này: nó luôn dừng ở bước 1, nên chỉ tốn thêm 1,6× token và 1,9× latency mà không cải thiện gì.
- Trước khi quyết định cuối cùng, cần một bộ câu hỏi lớn hơn (đặc biệt là câu conflict/aggregation) và một judge thuộc họ model khác.
