//! Typed model of the DataCite Metadata Schema 4.5 kernel (subset).
//!
//! The subset covers every property this crate can populate from a PDF plus
//! all schema-mandatory properties. Closed vocabularies are Rust enums, so an
//! out-of-vocabulary instance is unrepresentable. Field order in [`Resource`]
//! mirrors the XSD sequence; the XML serializer relies on it.
//!
//! Spec of record: `vendor/specs/datacite/metadata.xsd`
//! (kernel-4.5, sha256 e37de897a5bfc51f…).

use serde::Serialize;

/// DataCite standard value for required-but-unknown information.
pub const UNAV: &str = ":unav";

#[derive(Debug, Clone, Serialize)]
pub struct Resource {
    /// The primary identifier. DataCite requires identifierType="DOI";
    /// `:unav` (with provenance) is emitted when no DOI was found — the XSD
    /// requires a non-empty identifier value.
    pub identifier: Identifier,
    pub creators: Vec<Creator>,
    pub titles: Vec<Title>,
    pub publisher: String,
    /// Four digits; "0000" when unknown (validates against yearType).
    pub publication_year: String,
    pub resource_type: ResourceType,
    #[serde(skip_serializing_if = "Vec::is_empty")]
    pub dates: Vec<DateEntry>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub language: Option<String>,
    #[serde(skip_serializing_if = "Vec::is_empty")]
    pub alternate_identifiers: Vec<AlternateIdentifier>,
    #[serde(skip_serializing_if = "Vec::is_empty")]
    pub formats: Vec<String>,
    #[serde(skip_serializing_if = "Vec::is_empty")]
    pub descriptions: Vec<Description>,
}

#[derive(Debug, Clone, Serialize)]
pub struct Identifier {
    pub value: String,
    /// Fixed by the schema.
    pub identifier_type: &'static str, // always "DOI"
}

impl Identifier {
    pub fn doi(value: impl Into<String>) -> Self {
        Self {
            value: value.into(),
            identifier_type: "DOI",
        }
    }
    pub fn missing() -> Self {
        Self {
            value: UNAV.into(),
            identifier_type: "DOI",
        }
    }
}

#[derive(Debug, Clone, Serialize)]
pub struct Creator {
    pub name: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub name_type: Option<NameType>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub given_name: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub family_name: Option<String>,
}

impl Creator {
    pub fn personal(name: impl Into<String>) -> Self {
        let name = name.into();
        // "Family, Given" split when the DocInfo/XMP value uses that form.
        let (family, given) = match name.split_once(',') {
            Some((f, g)) if !g.trim().is_empty() => {
                (Some(f.trim().to_string()), Some(g.trim().to_string()))
            }
            _ => (None, None),
        };
        Self {
            name,
            name_type: Some(NameType::Personal),
            given_name: given,
            family_name: family,
        }
    }
    pub fn unknown() -> Self {
        Self {
            name: UNAV.into(),
            name_type: None,
            given_name: None,
            family_name: None,
        }
    }
}

#[derive(Debug, Clone, Copy, Serialize)]
pub enum NameType {
    Organizational,
    Personal,
}

impl NameType {
    pub fn as_str(&self) -> &'static str {
        match self {
            NameType::Organizational => "Organizational",
            NameType::Personal => "Personal",
        }
    }
}

#[derive(Debug, Clone, Serialize)]
pub struct Title {
    pub value: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub title_type: Option<TitleType>,
}

/// Closed vocabulary: datacite-titleType-v4.xsd.
#[derive(Debug, Clone, Copy, Serialize)]
pub enum TitleType {
    AlternativeTitle,
    Subtitle,
    TranslatedTitle,
    Other,
}

impl TitleType {
    pub fn as_str(&self) -> &'static str {
        match self {
            TitleType::AlternativeTitle => "AlternativeTitle",
            TitleType::Subtitle => "Subtitle",
            TitleType::TranslatedTitle => "TranslatedTitle",
            TitleType::Other => "Other",
        }
    }
}

#[derive(Debug, Clone, Serialize)]
pub struct ResourceType {
    /// Free-text refinement, e.g. "PDF document".
    pub value: String,
    pub general: ResourceTypeGeneral,
}

/// Closed vocabulary: datacite-resourceType-v4.xsd (4.5 edition).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
pub enum ResourceTypeGeneral {
    Audiovisual,
    Book,
    BookChapter,
    Collection,
    ComputationalNotebook,
    ConferencePaper,
    ConferenceProceeding,
    DataPaper,
    Dataset,
    Dissertation,
    Event,
    Image,
    Instrument,
    InteractiveResource,
    Journal,
    JournalArticle,
    Model,
    OutputManagementPlan,
    PeerReview,
    PhysicalObject,
    Preprint,
    Report,
    Service,
    Software,
    Sound,
    Standard,
    StudyRegistration,
    Text,
    Workflow,
    Other,
}

impl ResourceTypeGeneral {
    pub fn as_str(&self) -> &'static str {
        use ResourceTypeGeneral::*;
        match self {
            Audiovisual => "Audiovisual",
            Book => "Book",
            BookChapter => "BookChapter",
            Collection => "Collection",
            ComputationalNotebook => "ComputationalNotebook",
            ConferencePaper => "ConferencePaper",
            ConferenceProceeding => "ConferenceProceeding",
            DataPaper => "DataPaper",
            Dataset => "Dataset",
            Dissertation => "Dissertation",
            Event => "Event",
            Image => "Image",
            Instrument => "Instrument",
            InteractiveResource => "InteractiveResource",
            Journal => "Journal",
            JournalArticle => "JournalArticle",
            Model => "Model",
            OutputManagementPlan => "OutputManagementPlan",
            PeerReview => "PeerReview",
            PhysicalObject => "PhysicalObject",
            Preprint => "Preprint",
            Report => "Report",
            Service => "Service",
            Software => "Software",
            Sound => "Sound",
            Standard => "Standard",
            StudyRegistration => "StudyRegistration",
            Text => "Text",
            Workflow => "Workflow",
            Other => "Other",
        }
    }
}

#[derive(Debug, Clone, Serialize)]
pub struct DateEntry {
    /// W3CDTF / ISO 8601 date or date-time.
    pub value: String,
    pub date_type: DateType,
}

/// Closed vocabulary: datacite-dateType-v4.xsd.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
pub enum DateType {
    Accepted,
    Available,
    Copyrighted,
    Collected,
    Created,
    Issued,
    Submitted,
    Updated,
    Valid,
    Withdrawn,
    Other,
}

impl DateType {
    pub fn as_str(&self) -> &'static str {
        use DateType::*;
        match self {
            Accepted => "Accepted",
            Available => "Available",
            Copyrighted => "Copyrighted",
            Collected => "Collected",
            Created => "Created",
            Submitted => "Submitted",
            Issued => "Issued",
            Updated => "Updated",
            Valid => "Valid",
            Withdrawn => "Withdrawn",
            Other => "Other",
        }
    }
}

#[derive(Debug, Clone, Serialize)]
pub struct AlternateIdentifier {
    pub value: String,
    /// Free-text per schema (xs:string attribute), e.g. "arXiv", "ISBN".
    pub alternate_identifier_type: String,
}

#[derive(Debug, Clone, Serialize)]
pub struct Description {
    pub value: String,
    pub description_type: DescriptionType,
}

/// Closed vocabulary: datacite-descriptionType-v4.xsd.
#[derive(Debug, Clone, Copy, Serialize)]
pub enum DescriptionType {
    Abstract,
    Methods,
    SeriesInformation,
    TableOfContents,
    TechnicalInfo,
    Other,
}

impl DescriptionType {
    pub fn as_str(&self) -> &'static str {
        use DescriptionType::*;
        match self {
            Abstract => "Abstract",
            Methods => "Methods",
            SeriesInformation => "SeriesInformation",
            TableOfContents => "TableOfContents",
            TechnicalInfo => "TechnicalInfo",
            Other => "Other",
        }
    }
}
