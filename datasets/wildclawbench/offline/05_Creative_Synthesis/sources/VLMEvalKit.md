# VLMEvalKit

## Project

VLMEvalKit is OpenCompass's open-source PyTorch toolkit for reproducible evaluation of large multimodal models. It connects model adapters to benchmark datasets and records predictions and scores. Researchers can compare results using the OpenVLM Leaderboard. The public project address is https://github.com/open-compass/VLMEvalKit/.

## Model and benchmark coverage

The authors' archived publication abstract describes more than 450 configurations, including open-weight models and proprietary APIs, and more than 330 benchmarks. These are counts from the archived abstract. The coverage it describes includes document understanding, video and audio, GUI grounding, spatial and scientific reasoning, safety, and multi-turn dialogue.

## How an evaluation works

Choose a benchmark and configure a model. Existing supported models share an interface for generation. A researcher integrating another model implements that interface. The toolkit manages input preparation, distributed inference where available, post-processing of predictions and calculation of the benchmark's metrics. Publish the benchmark, model, configuration and result together so that the comparison can be reproduced.

An example in this distribution evaluates OCRBench v1. Each row in its tab-separated data carries an item identifier, question, image, expected answer and category. The model receives a question and its image; its predicted output is compared with the accepted answer under the benchmark metric. The benchmark report can include overall and per-category results, the model configuration and the inference count.

## Sources

- The authors’ publication, *VLMEvalKit: An Open-Source Toolkit for Evaluating Large Multi-Modality Models*, DOI 10.1145/3664647.3685520. The abstract was preserved in OpenAlex work W4403791888, in the corpus object `834b52f182f74ba326b65b744ff33204d21b21f89bf461c43fe41c8b842ee259`.
- Ziyu Liu's archived project page, https://liuziyu77.github.io/, identifies the toolkit as a project for reproducible multimodal evaluation.
- The local WildClawBench OCRBench task supplies an example of preparing image-question data and reporting results. The example illustrates workflow. It supplies no VLMEvalKit model scores.
