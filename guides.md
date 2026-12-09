---
layout: default
title: Buying Guides
description: Our buying guides for dog and cat gear, in one place. Each one compares the picks for a single kind of product and says what to skip.
permalink: /guides/
---
{%- comment -%}
  Every guide in _data/home_guides.json, in that order: the full list behind
  "See all guides" on the home page, which shows the first 8. Same card and
  same loop as _layouts/home.html (hg_-prefixed, because Liquid assigns are
  global). The last row is centred by .guides-index, so any count looks even.
{%- endcomment -%}
<section class="section">
  <div class="wrap">
    <nav class="crumb" aria-label="Breadcrumb">
      <a href="{{ site.baseurl }}/">All reviews</a>
      &rsaquo;
      Buying guides
    </nav>
    <div class="section-head">
      <h1>buying guides</h1>
      <span class="count">{{ site.data.home_guides.slugs.size }} guides</span>
    </div>
    <p class="standfirst">Start here if you know what you need and want the short list. Each guide covers one kind of product for dogs or cats.</p>
    <ul class="related-list guides-index">
      {%- for hg_slug in site.data.home_guides.slugs -%}
        {%- for hg_post in site.posts -%}
          {%- if hg_post.slug == hg_slug -%}
            {%- assign hg_topic = hg_post.categories | first -%}
            {%- assign hg_label = site.data.categories.topics | where: "slug", hg_topic | first -%}
            {%- assign hg_thumb = "/assets/images/thumbs/" | append: hg_post.slug | append: ".jpg" -%}
            {%- assign hg_thumb_file = site.static_files | where: "path", hg_thumb | first %}
      <li class="related-card">
        <a href="{{ hg_post.url | prepend: site.baseurl }}">
          {%- if hg_thumb_file %}
          <img src="{{ site.baseurl }}{{ hg_thumb }}" alt="" width="800" height="600" loading="lazy" decoding="async">
          {%- elsif hg_post.image %}
          <img src="{{ hg_post.image }}" alt="" loading="lazy" decoding="async">
          {%- endif %}
          <span class="eyebrow">{{ hg_label.label | default: hg_topic }}</span>
          <span class="related-title">{{ hg_post.title }}</span>
        </a>
      </li>
            {%- break -%}
          {%- endif -%}
        {%- endfor -%}
      {%- endfor %}
    </ul>
  </div>
</section>
