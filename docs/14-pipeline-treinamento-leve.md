# Pipeline de Treinamento Leve (`ml-nodulo`)

O pacote `ml-nodulo` implementa o pipeline de treinamento leve com isolamento de núcleos e pré-processamento probabilístico descrito na [Issue #2](https://github.com/nodulo-os/nodulo/issues/2), mantendo a arquitetura separada da API Go (`core-nodulo`) e compatível com modelos leves e adaptadores estilo HuggingFace/PEFT (Qwen, Llama e equivalentes).

## Arquitetura dos 3 Pilares

1. **Isolamento de Núcleos de Pesos (`ml_nodulo.core_isolation`)**
   - Congela integralmente os parâmetros do backbone (`requires_grad=False`) com asserção explícita (`BackboneIsolator.assert_backbone_frozen`).
   - Injeta adaptadores leves **LoRA** ou **HydraLoRA** (projeção $A$ compartilhada e cabeças especialistas $B_i$, com isolamento estrito de gradientes por especialista ativo).
   - Persiste e restaura checkpoints contendo exclusivamente os tensores dos adaptadores (`save_adapters` / `load_adapters` com `weights_only=True`).

2. **Isolamento de Processamento e Hardware Affinity (`ml_nodulo.affinity`)**
   - `resolve_device`: detecção universal de aceleradores (`cuda`, `rocm`, `directml` para GPUs AMD no Windows 11 como a RX 7800 XT, `xpu`, `mps` e fallback `cpu`).
   - `CoreAffinityConfig` e `partition_cpu_cores`: particionamento disjunto entre núcleos de CPU do processo de treino (*trainer*) e *workers* do `DataLoader`, com inicializador *picklable* compatível com `spawn` no Windows e controle de threads BLAS/OpenMP (`OMP_NUM_THREADS=1`, `MKL_NUM_THREADS=1`).
   - `PipelineProfiler`: mede razão de espera de dados (`data_wait_ratio`, inspirado no *Plumber*), throughput, pico de RSS e pico de VRAM quando suportado.

3. **Pré-processamento Probabilístico e Roteamento Esparso (`ml_nodulo.probabilistic` e `ml_nodulo.routing`)**
   - `ProbabilisticRelevanceGate`: estima entropia preditiva e informação mútua epistêmica (via MC-Dropout) para filtrar ruído fora de domínio mantendo um piso mínimo configurável por lote.
   - `UnbiasedDynamicPruner`: poda dinâmica $\mathcal{O}(1)$ por amostra inspirada no *InfoBatch*, com reescalonamento de perda por $\frac{1}{1-p}$ (estimador não-viesado do gradiente) e *annealing* nas épocas finais.
   - `BayesianSparseRouter`: roteamento esparso Top-$k$ / Switch Top-1 com ruído gaussiano opcional e perda auxiliar de balanceamento de carga ($\mathcal{L}_{\text{aux}}$) para prevenir colapso de especialistas.

## Instalação local e desenvolvimento

Crie e ative o ambiente virtual dedicado dentro de `ml-nodulo/`:

```powershell
python -m venv ml-nodulo/.venv
ml-nodulo\.venv\Scripts\python.exe -m pip install -e "ml-nodulo[dev]"
```

Extras opcionais disponíveis no `ml-nodulo/pyproject.toml`:
- `ml-nodulo[hf]`: suporte a `transformers` e `peft` (`build_peft_lora_config`).
- `ml-nodulo[directml]`: backend DirectML para aceleração em GPUs AMD/Intel/NVIDIA no Windows 11.

## Testes, lint e benchmark comparativo

Execute lint, formatação e a suíte completa de testes:

```powershell
ml-nodulo\.venv\Scripts\ruff.exe check ml-nodulo/src ml-nodulo/tests
ml-nodulo\.venv\Scripts\ruff.exe format --check ml-nodulo/src ml-nodulo/tests
ml-nodulo\.venv\Scripts\pytest.exe ml-nodulo/tests
```

Execute o benchmark de ablação em 4 cenários (`baseline_full`, `frozen_lora`, `frozen_lora_prob` e `full_pipeline`):

```powershell
ml-nodulo\.venv\Scripts\python.exe -m ml_nodulo.benchmarks.run_benchmark --quick --device cpu --workers 0
```

Para salvar relatórios em JSON e Markdown:

```powershell
ml-nodulo\.venv\Scripts\python.exe -m ml_nodulo.benchmarks.run_benchmark --output-dir ml-nodulo/artifacts/benchmark
```

## Critério de evolução híbrida (Python → Rust) e privacidade

- O `PipelineProfiler` expõe `data_wait_ratio` e `input_bottleneck_detected`: caso o carregamento/pré-processamento em CPU ultrapasse o limiar configurado (padrão `0.30`) em cargas institucionais reais, o estágio de ingestão ou o motor de treino pode ser portado para Rust (`Burn` + WGPU) sem alterar o contrato HTTP/Go do `core-nodulo`.
- Nunca inclua datasets acadêmicos identificáveis, dumps ou segredos no repositório; mantenha diretórios de saída como `ml-nodulo/artifacts/` e `ml-nodulo/checkpoints/` fora do controle de versão.
