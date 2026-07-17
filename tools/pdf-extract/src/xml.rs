//! Serialize a [`Resource`] to DataCite kernel-4.5 XML.
//!
//! Element order follows the XSD `xs:sequence` exactly (identifier, creators,
//! titles, publisher, publicationYear, resourceType, dates, language,
//! alternateIdentifiers, formats, descriptions); sequence order is load-bearing
//! for validation.

use std::io::Cursor;

use quick_xml::events::{BytesDecl, BytesEnd, BytesStart, BytesText, Event};
use quick_xml::Writer;

use crate::model::*;

const NS: &str = "http://datacite.org/schema/kernel-4";
const XSI: &str = "http://www.w3.org/2001/XMLSchema-instance";
const LOC: &str =
    "http://datacite.org/schema/kernel-4 http://schema.datacite.org/meta/kernel-4.5/metadata.xsd";

pub fn to_xml(r: &Resource) -> Result<String, quick_xml::Error> {
    let mut w = Writer::new_with_indent(Cursor::new(Vec::new()), b' ', 2);
    w.write_event(Event::Decl(BytesDecl::new("1.0", Some("UTF-8"), None)))?;

    let mut root = BytesStart::new("resource");
    root.push_attribute(("xmlns", NS));
    root.push_attribute(("xmlns:xsi", XSI));
    root.push_attribute(("xsi:schemaLocation", LOC));
    w.write_event(Event::Start(root))?;

    // identifier
    let mut id = BytesStart::new("identifier");
    id.push_attribute(("identifierType", r.identifier.identifier_type));
    w.write_event(Event::Start(id))?;
    w.write_event(Event::Text(BytesText::new(&r.identifier.value)))?;
    w.write_event(Event::End(BytesEnd::new("identifier")))?;

    // creators
    w.write_event(Event::Start(BytesStart::new("creators")))?;
    for c in &r.creators {
        w.write_event(Event::Start(BytesStart::new("creator")))?;
        let mut cn = BytesStart::new("creatorName");
        if let Some(nt) = c.name_type {
            cn.push_attribute(("nameType", nt.as_str()));
        }
        w.write_event(Event::Start(cn))?;
        w.write_event(Event::Text(BytesText::new(&c.name)))?;
        w.write_event(Event::End(BytesEnd::new("creatorName")))?;
        if let Some(g) = &c.given_name {
            simple(&mut w, "givenName", g)?;
        }
        if let Some(f) = &c.family_name {
            simple(&mut w, "familyName", f)?;
        }
        w.write_event(Event::End(BytesEnd::new("creator")))?;
    }
    w.write_event(Event::End(BytesEnd::new("creators")))?;

    // titles
    w.write_event(Event::Start(BytesStart::new("titles")))?;
    for t in &r.titles {
        let mut te = BytesStart::new("title");
        if let Some(tt) = t.title_type {
            te.push_attribute(("titleType", tt.as_str()));
        }
        w.write_event(Event::Start(te))?;
        w.write_event(Event::Text(BytesText::new(&t.value)))?;
        w.write_event(Event::End(BytesEnd::new("title")))?;
    }
    w.write_event(Event::End(BytesEnd::new("titles")))?;

    simple(&mut w, "publisher", &r.publisher)?;
    simple(&mut w, "publicationYear", &r.publication_year)?;

    let mut rt = BytesStart::new("resourceType");
    rt.push_attribute(("resourceTypeGeneral", r.resource_type.general.as_str()));
    w.write_event(Event::Start(rt))?;
    w.write_event(Event::Text(BytesText::new(&r.resource_type.value)))?;
    w.write_event(Event::End(BytesEnd::new("resourceType")))?;

    if !r.dates.is_empty() {
        w.write_event(Event::Start(BytesStart::new("dates")))?;
        for d in &r.dates {
            let mut de = BytesStart::new("date");
            de.push_attribute(("dateType", d.date_type.as_str()));
            w.write_event(Event::Start(de))?;
            w.write_event(Event::Text(BytesText::new(&d.value)))?;
            w.write_event(Event::End(BytesEnd::new("date")))?;
        }
        w.write_event(Event::End(BytesEnd::new("dates")))?;
    }

    if let Some(lang) = &r.language {
        simple(&mut w, "language", lang)?;
    }

    if !r.alternate_identifiers.is_empty() {
        w.write_event(Event::Start(BytesStart::new("alternateIdentifiers")))?;
        for a in &r.alternate_identifiers {
            let mut ae = BytesStart::new("alternateIdentifier");
            ae.push_attribute((
                "alternateIdentifierType",
                a.alternate_identifier_type.as_str(),
            ));
            w.write_event(Event::Start(ae))?;
            w.write_event(Event::Text(BytesText::new(&a.value)))?;
            w.write_event(Event::End(BytesEnd::new("alternateIdentifier")))?;
        }
        w.write_event(Event::End(BytesEnd::new("alternateIdentifiers")))?;
    }

    if !r.formats.is_empty() {
        w.write_event(Event::Start(BytesStart::new("formats")))?;
        for f in &r.formats {
            simple(&mut w, "format", f)?;
        }
        w.write_event(Event::End(BytesEnd::new("formats")))?;
    }

    if !r.descriptions.is_empty() {
        w.write_event(Event::Start(BytesStart::new("descriptions")))?;
        for d in &r.descriptions {
            let mut de = BytesStart::new("description");
            de.push_attribute(("descriptionType", d.description_type.as_str()));
            w.write_event(Event::Start(de))?;
            w.write_event(Event::Text(BytesText::new(&d.value)))?;
            w.write_event(Event::End(BytesEnd::new("description")))?;
        }
        w.write_event(Event::End(BytesEnd::new("descriptions")))?;
    }

    w.write_event(Event::End(BytesEnd::new("resource")))?;
    let bytes = w.into_inner().into_inner();
    Ok(String::from_utf8(bytes).expect("writer produced valid UTF-8"))
}

fn simple(
    w: &mut Writer<Cursor<Vec<u8>>>,
    name: &str,
    text: &str,
) -> Result<(), quick_xml::Error> {
    w.write_event(Event::Start(BytesStart::new(name)))?;
    w.write_event(Event::Text(BytesText::new(text)))?;
    w.write_event(Event::End(BytesEnd::new(name)))?;
    Ok(())
}
