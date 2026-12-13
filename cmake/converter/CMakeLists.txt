mozc_library(history_reconstructor.cc DEPENDS mozc::protocol::protocol mozc::dictionary::pos_matcher mozc::base::util mozc::converter::segments mozc::base::strings)
mozc_library(segments.cc DEPENDS
    absl::log absl::check mozc::base::vlog
    mozc::converter::candidate
    )
mozc_library(reverse_converter.cc DEPENDS mozc::protocol::protocol mozc::converter::segments mozc::composer::composer mozc::base::strings)
mozc_library(converter.cc DEPENDS
    mozc::protocol::protocol
    mozc::converter::history_reconstructor
    mozc::converter::reverse_converter
    mozc::engine::modules
    absl::function_ref)
mozc_library(key_corrector.cc DEPENDS
    mozc::protocol::protocol
    mozc::base::util
    mozc::base::vlog)
mozc_library(lattice.cc DEPENDS
        absl::no_destructor absl::log absl::check
    absl::str_format)
mozc_library(candidate.cc DEPENDS
    mozc::protocol::protocol
    mozc::base::vlog
    mozc::base::number_util
    mozc::base::util
    mozc::prediction::suggestion_filter)

mozc_library(candidate_filter.cc DEPENDS
    mozc::protocol::protocol
    mozc::converter::segments
    mozc::base::vlog
    mozc::base::number_util
    mozc::base::util
    mozc::prediction::suggestion_filter
    mozc::dictionary::pos_matcher)
mozc_library(nbest_generator.cc DEPENDS
    mozc::protocol::protocol
    mozc::converter::segmenter
    mozc::converter::connector
    mozc::converter::candidate_filter
    mozc::converter::segments)
mozc_library(immutable_converter.cc DEPENDS
    mozc::base::util
    mozc::converter::key_corrector
    mozc::converter::lattice
    mozc::converter::segments
    mozc::converter::segmenter
    mozc::converter::connector
    mozc::converter::nbest_generator
    mozc::dictionary::pos_matcher
    mozc::engine::modules)
mozc_library(converter_util.cc DEPENDS
    mozc::converter::segments
    absl::check
    absl::strings
    absl::algorithm_container)
mozc_library(connector.cc DEPENDS absl::log absl::check absl::statusor absl::span)
mozc_library(segmenter.cc DEPENDS absl::log absl::memory absl::status absl::statusor)
mozc_library(gen_segmenter_bitarray.cc DEPENDS mozc::protocol::segmenter_data_pb mozc::base::file_stream)
