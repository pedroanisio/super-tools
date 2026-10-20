//! OCR engines. Two backends behind one small interface, both returning
//! line-level `Region`s (text + confidence + a page-space box):
//!
//! * **tesseract** — shells to the `tesseract` CLI with TSV output, groups the
//!   word rows into lines. Fast, CPU, plain text. The pragmatic default.
//! * **oar-ocr** — in-process PP-OCRv5 (ONNX Runtime); CPU or, with a CUDA
//!   runtime present, GPU. Slower but emits detection boxes natively.
//!
//! Boxes are converted to PDF user space (points, origin bottom-left) so they
//! line up with pdf-extract's `layout_runs`/word-span geometry.

use std::collections::BTreeMap;
use std::path::Path;
use std::process::Command;

use anyhow::{bail, Context, Result};
use oar_ocr::core::config::{OrtExecutionProvider, OrtSessionConfig};
use oar_ocr::oarocr::{OAROCRBuilder, OAROCR};
use oar_ocr::utils::load_image;

/// One OCR'd line: text + mean confidence (0..100) + box in PDF points.
pub struct Region {
    pub text: String,
    pub confidence: f64,
    pub bbox: [f64; 4], // x0, y0, x1, y1 — PDF points, origin bottom-left
}

/// Image px (top-left origin) -> PDF points (bottom-left). `scale` = px/point.
fn to_points(l: f64, t: f64, r: f64, b: f64, scale: f64, page_h_px: f64) -> [f64; 4] {
    [
        l / scale,
        (page_h_px - b) / scale,
        r / scale,
        (page_h_px - t) / scale,
    ]
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Device {
    Cpu,
    Cuda(i32),
}

impl std::str::FromStr for Device {
    type Err = String;
    fn from_str(s: &str) -> std::result::Result<Self, Self::Err> {
        match s {
            "cpu" => Ok(Self::Cpu),
            "cuda" => Ok(Self::Cuda(0)),
            _ => s
                .strip_prefix("cuda:")
                .filter(|id| !id.is_empty() && id.bytes().all(|c| c.is_ascii_digit()))
                .and_then(|id| id.parse::<i32>().ok())
                .map(Self::Cuda)
                .ok_or_else(|| format!("unknown --device '{s}' (cpu, cuda or cuda:N)")),
        }
    }
}

pub enum Engine {
    Tesseract { lang: String },
    Oar(Box<OAROCR>),
}

fn oar_session_config(device: Device) -> OrtSessionConfig {
    let Device::Cuda(id) = device else {
        return OrtSessionConfig::new().with_execution_providers(vec![OrtExecutionProvider::CPU]);
    };
    OrtSessionConfig::new().with_execution_providers(vec![
        OrtExecutionProvider::CUDA {
            device_id: Some(id),
            gpu_mem_limit: None,
            arena_extend_strategy: None,
            cudnn_conv_algo_search: None,
            cudnn_conv_use_max_workspace: None,
        },
        OrtExecutionProvider::CPU, // fallback
    ])
}

impl Engine {
    pub fn name(&self) -> &'static str {
        match self {
            Engine::Tesseract { .. } => "tesseract",
            Engine::Oar(_) => "oar-ocr",
        }
    }

    pub fn tesseract(lang: &str) -> Self {
        Engine::Tesseract {
            lang: lang.to_string(),
        }
    }

    /// Build the PP-OCRv5 pipeline once (models auto-download to ~/.oar).
    /// `device` = "cpu" | "cuda" | "cuda:N"; CUDA needs a CUDA/cuDNN runtime.
    pub fn oar(device: Device) -> Result<Self> {
        let mut b = OAROCRBuilder::new(
            "pp-ocrv5_mobile_det.onnx",
            "pp-ocrv5_mobile_rec.onnx",
            "ppocrv5_dict.txt",
        );
        if matches!(device, Device::Cuda(_)) {
            let cfg = oar_session_config(device);
            b = b.ort_session(cfg);
        }
        Ok(Engine::Oar(Box::new(
            b.build().context("build oar-ocr pipeline")?,
        )))
    }

    pub fn ocr_page(
        &self,
        png: &Path,
        page_h_px: f64,
        scale: f64,
        min_conf: f64,
    ) -> Result<Vec<Region>> {
        match self {
            Engine::Tesseract { lang } => tesseract_page(png, lang, page_h_px, scale, min_conf),
            Engine::Oar(ocr) => oar_page(ocr, png, page_h_px, scale, min_conf),
        }
    }
}

fn tesseract_page(
    png: &Path,
    lang: &str,
    page_h_px: f64,
    scale: f64,
    min_conf: f64,
) -> Result<Vec<Region>> {
    let out = Command::new("tesseract")
        .arg(png)
        .arg("stdout")
        .arg("-l")
        .arg(lang)
        .arg("tsv")
        .output()
        .context("running `tesseract` (is it installed?)")?;
    if !out.status.success() {
        bail!(
            "tesseract failed: {}",
            String::from_utf8_lossy(&out.stderr).trim()
        );
    }
    let tsv = String::from_utf8_lossy(&out.stdout);

    // Group word rows (level 5) into lines by (block, paragraph, line). BTreeMap
    // key order == reading order. Accumulate: words, unioned box, conf sum/count.
    type Acc = (Vec<String>, [f64; 4], f64, u32);
    let mut lines: BTreeMap<(i64, i64, i64), Acc> = BTreeMap::new();
    for row in tsv.lines().skip(1) {
        let f: Vec<&str> = row.split('\t').collect();
        if f.len() < 12 || f[0] != "5" {
            continue;
        }
        let conf: f64 = f[10].parse().unwrap_or(-1.0);
        let word = f[11].trim();
        if conf < min_conf || word.is_empty() {
            continue;
        }
        let key = (
            f[2].parse().unwrap_or(0),
            f[3].parse().unwrap_or(0),
            f[4].parse().unwrap_or(0),
        );
        let (l, t, w, h): (f64, f64, f64, f64) =
            (f[6].parse()?, f[7].parse()?, f[8].parse()?, f[9].parse()?);
        let e = lines.entry(key).or_insert((
            Vec::new(),
            [f64::MAX, f64::MAX, f64::MIN, f64::MIN],
            0.0,
            0,
        ));
        e.0.push(word.to_string());
        e.1[0] = e.1[0].min(l);
        e.1[1] = e.1[1].min(t);
        e.1[2] = e.1[2].max(l + w);
        e.1[3] = e.1[3].max(t + h);
        e.2 += conf;
        e.3 += 1;
    }

    Ok(lines
        .into_values()
        .filter(|(_, _, _, n)| *n > 0)
        .map(|(words, bb, csum, n)| Region {
            text: words.join(" "),
            confidence: csum / n as f64,
            bbox: to_points(bb[0], bb[1], bb[2], bb[3], scale, page_h_px),
        })
        .collect())
}

fn oar_page(
    ocr: &OAROCR,
    png: &Path,
    page_h_px: f64,
    scale: f64,
    min_conf: f64,
) -> Result<Vec<Region>> {
    let img = load_image(png).context("loading page image")?;
    let results = ocr.predict(vec![img]).context("oar-ocr predict")?;
    let mut regions = Vec::new();
    if let Some(r) = results.first() {
        for reg in &r.text_regions {
            let conf = reg.confidence.unwrap_or(0.0) as f64 * 100.0;
            let text = reg.text.as_ref().map(|t| t.to_string()).unwrap_or_default();
            if conf < min_conf || text.trim().is_empty() {
                continue;
            }
            let b = &reg.bounding_box;
            regions.push(Region {
                text,
                confidence: conf,
                bbox: to_points(
                    b.x_min() as f64,
                    b.y_min() as f64,
                    b.x_max() as f64,
                    b.y_max() as f64,
                    scale,
                    page_h_px,
                ),
            });
        }
    }
    Ok(regions)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_device_parser() {
        for (input, expected) in [
            ("cpu", Device::Cpu),
            ("cuda", Device::Cuda(0)),
            ("cuda:3", Device::Cuda(3)),
        ] {
            assert_eq!(input.parse::<Device>().unwrap(), expected, "{input}");
        }
        for input in [
            "cuda:",
            "cuda:x",
            "gpu",
            "cudax",
            "cuda:-1",
            "cuda:2147483648",
        ] {
            assert_eq!(
                input.parse::<Device>().unwrap_err(),
                format!("unknown --device '{input}' (cpu, cuda or cuda:N)")
            );
        }
    }

    #[test]
    fn test_cuda_device_three_provider() {
        let config = oar_session_config("cuda:3".parse().unwrap());
        match config.execution_providers.as_deref().unwrap() {
            [OrtExecutionProvider::CUDA { device_id, .. }, OrtExecutionProvider::CPU] => {
                assert_eq!(*device_id, Some(3))
            }
            _ => panic!("expected CUDA with CPU fallback"),
        }
    }

    #[test]
    fn test_points_scaled_bottom_left_origin() {
        assert_eq!(
            to_points(10.0, 20.0, 30.0, 50.0, 2.0, 200.0),
            [5.0, 75.0, 15.0, 90.0]
        );
    }

    #[test]
    fn test_tesseract_constructor_and_name() {
        let engine = Engine::tesseract("fra+eng");
        assert_eq!(engine.name(), "tesseract");
        match engine {
            Engine::Tesseract { lang } => assert_eq!(lang, "fra+eng"),
            _ => panic!("wrong engine"),
        }
    }
}
