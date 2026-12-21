# Future topics

Topics for document runs that would round out the homepage's coverage of AI engineering, the parts a book on the field would have that no published run covers yet. Listed by Claude on 2026-12-17 at the user's request ("just to cover all aspects of the field"), compared against the titles in the homepage's tutorials.json and essays.json. Roughly in the order a book would put them; the first two are the foundations the later ones build on, and the recommended next runs. A topic leaves this list when its run is published.

1. **How a language model works inside:** tokenization, embeddings, attention, the transformer and sampling. The foundation chapter; the interpretability piece assumes it. *Written 2026-12-16 (run llm-inside), chapter 1 of the homepage series.*
2. **Fine-tuning and adaptation:** supervised fine-tuning, LoRA, preference tuning (DPO, RLHF), and when fine-tuning beats prompting or retrieval. The reinforcement-learning tutorial touches it without teaching it. *Written 2026-12-17 (run fine-tuning, every pause answered by the stand-in), chapter 5 of the homepage series.*
3. **Data for AI systems:** collecting, cleaning and labelling data, synthetic data, data contamination, and data's value compared with model size. The data-governance study covers the policy side, not this engineering side. *Written 2026-12-18 (run data-for-ai, the stand-in at every pause), chapter 57 of the homepage series.*
4. **Building agents:** tool calling, structured output, the Model Context Protocol, planning loops, memory and multi-agent patterns. Published runs cover what agents learn and how they misbehave, not how to build one.
5. **Running AI in production:** tracing, monitoring, drift, cost and latency budgets, caching, model routing and fallbacks (LLMOps).
6. **Guardrails and safety in applications:** prompt-injection defences, output filtering, refusals, and red-teaming your own product. The security tutorial covers attacks in general, not an application's defences.
7. **Regulation and responsible use:** the EU AI Act, liability, privacy and personal data, copyright of training data, and documentation such as model cards.
8. **Designing products around AI:** user experience for uncertain outputs, human-in-the-loop design, showing confidence and sources, and when not to use AI.
